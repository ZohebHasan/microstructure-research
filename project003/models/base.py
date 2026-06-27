"""StrategyModel — the shared model pipeline.

Every strategy model (model001, model002, …) is a `StrategyModel`. The
base owns ALL plumbing — the order pipeline, the position state machine,
restart recovery, the stuck-exit retry, the EOD watchdog, the daily cap.
Subclasses implement ONLY strategy: entry scoring, the exit cascade, and
the model-specific accounting hooks.

Pipeline (identical for every model):

    Model (signals) → Allocator (picks contract + sizes) → OMS → IBKR

The model emits two intents and nothing else:

  - `submit_entry(direction)`   — "open a {direction} position"
  - `submit_exit(result, …)`    — "close it" (or partially cut it)

Both are SYNCHRONOUS calls into the `CapitalAllocator` (model001's
proven pattern). There is no async orchestrator and no in-memory-only
trade dict: position identity is reconstructed from the position
registry on boot, so a mid-trade restart can never wedge the model.

State machine:

    CLOSED ──submit_entry──▶ INTENT ──allocator ok──▶ OPEN
       ▲                       │                       │
       │                allocator refuse          submit_exit
       │                       ▼                       ▼
       └──────────────────── CLOSED              PENDING_SELL
       │                                               │
       └── full close ─────────────────────────────────┤
                                                        │
            partial fill / failure ──▶ back to OPEN ◀───┘

INTENT and PENDING_SELL are brief windows held only for the duration of
the synchronous allocator round-trip; they exist so a concurrent tick
cannot double-fire.

Paper/live mode lives at the broker edge — nothing in this module reads
`IBKR_LIVE` or branches on it.
"""
from __future__ import annotations

import datetime as dt
import enum
import logging
import os
import threading
import time
import traceback
import uuid
from abc import ABC, abstractmethod
from typing import Optional
from zoneinfo import ZoneInfo

log = logging.getLogger("models.base")
ET = ZoneInfo("America/New_York")

# Transient allocator-refusal reasons — the entry never reached IBKR, so
# the daily-entry counter is refunded (a refused fill must not burn a
# slot, or a stuck-rejecting symbol could blast through the cap).
TRANSIENT_REFUND_REASONS = (
    "owner_not_registered",
    "owner_has_open_claim",
    "no_pool",
    "no_owners",
    "insufficient_settled_cash",
    "cap_below_floor",
    "owner_blocked_by_halt",
    "active_trades_at_cap",
    "phantom_entry_fill",
    "mode_swap_in_progress",
    "panic_mode",
    # no_option: the option chain had no valid contract to buy at signal
    # time (stale chain, missing strike bracket, quotes not flowed yet).
    # 2026-05-20 incident: a stale option chain after an after-hours
    # restart produced 15 no_option refusals that each burned a daily-cap
    # slot, exhausting the 15/day cap and blocking the whole session.
    # Transient by definition — must refund the slot.
    "no_option",
)


class ModelState(enum.Enum):
    CLOSED = "closed"              # idle — no position, no intent
    INTENT = "intent"             # entry submitted, not yet confirmed
    OPEN = "open"                 # position confirmed live, cascade running
    PENDING_SELL = "pending_sell"  # exit submitted, not yet confirmed flat


class StrategyModel(ABC):
    """Base class for every strategy model.

    Subclasses set the config class-attrs below and implement the
    strategy hooks. Everything else — the pipeline, the state machine,
    recovery, retries — is inherited and identical across models.
    """

    # ── Config (subclass overrides) ──────────────────────────────────
    owner: str = "model"            # allocator owner key, e.g. "model001"
    owner_short: str = "m"          # trade_id prefix, e.g. "m1"
    want_pct: Optional[float] = None
    min_pct: Optional[float] = None
    contracts_cap: Optional[int] = None
    max_daily_entries: int = 0      # 0 = unlimited
    force_exit_min: float = 390.0   # minutes from 9:30 ET — EOD force close
    verification_want_pct: float = 0.03
    verification_cap: int = 1

    # F-RETRY-001 (2026-05-15): the model-layer exit retry loop was
    # deleted. The broker layer (`broker/negotiation.py`) now self-
    # recovers an exit via market-fallback after its 10s limit window,
    # so the model layer no longer schedules retries. The remaining
    # state — `_failed_exit_count`, `_last_failed_exit_at`,
    # `_stuck_exit_reason` — is kept for observability and to throttle
    # rapid re-submissions from the cascade.
    EXIT_THROTTLE_S = 2.0  # min gap between exit attempts

    def __init__(self):
        # Single state lock. RLock so a hook can re-enter (e.g. status
        # read inside an arming hook).
        self._lock = threading.RLock()

        self._enabled: bool = True
        # Paper-safe default — a fresh process never sends real orders
        # until the operator explicitly flips the mode.
        self._paper_mode: bool = True
        self._session_started: bool = False

        # Test mode — the model ignores its OWN strategy entry signals;
        # only an operator `force_entry` opens a position. Exit logic
        # (cascade, EOD watchdog, injected ticks) still runs, so scenario
        # runs stay deterministic while the exit pipeline is still
        # exercised. Implied on when the test harness is enabled so a
        # scenario run never races a live auto-trade.
        self._test_mode: bool = os.getenv("MH_TEST_HARNESS") == "1"

        # Reason the most recent `submit_entry` was refused, "" when the
        # last one succeeded. Lets `force_entry` (and the route layer)
        # tell the operator WHY an entry didn't arm instead of a generic
        # "returned without arming".
        self._last_entry_refusal: str = ""

        # ── Position state machine ──
        self._state: ModelState = ModelState.CLOSED

        # ── Position identity (kept under _lock) ──
        # Attribute names are deliberately the legacy ones so UI status
        # routes and any engine that reaches in keep working.
        self._active_osi: Optional[str] = None
        self._active_trade_id: Optional[str] = None
        self._active_direction: str = "long"
        self._entry_price: float = 0.0
        self._contracts: int = 0
        self._entry_epoch: float = 0.0

        # ── Daily entry cap ──
        self._entries_today: int = 0
        self._entries_today_date: Optional[dt.date] = None

        # ── Stuck-exit observability (no longer drives a retry loop) ──
        self._last_failed_exit_at: float = 0.0
        self._failed_exit_count: int = 0
        self._stuck_exit_reason: str = ""

        # ── EOD watchdog ──
        self._eod_stop = threading.Event()
        self._eod_thread: Optional[threading.Thread] = None

        # ── Lazy-restore throttle ──
        self._last_lazy_restore_probe: float = 0.0

    # ─────────────────────────────────────────────────────────────────
    # Mode / lifecycle properties
    # ─────────────────────────────────────────────────────────────────

    @property
    def paper_mode(self) -> bool:
        return self._paper_mode

    @paper_mode.setter
    def paper_mode(self, v: bool) -> None:
        self._paper_mode = bool(v)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, v: bool) -> None:
        self._enabled = bool(v)

    @property
    def test_mode(self) -> bool:
        return self._test_mode

    @test_mode.setter
    def test_mode(self, v: bool) -> None:
        self._test_mode = bool(v)
        log.info("%s: test_mode=%s", self.owner, self._test_mode)

    @property
    def state(self) -> ModelState:
        return self._state

    @property
    def position_active(self) -> bool:
        """True whenever there is a position or an intent in flight."""
        return self._state in (
            ModelState.INTENT, ModelState.OPEN, ModelState.PENDING_SELL,
        )

    # Legacy alias — UI status routes read `_position_active` directly,
    # and a couple of recovery/test paths clear it by assignment. The
    # setter is the supported way to externally force the position
    # state machine flat (e.g. a manual broker-stop fill, a harness
    # reset). Setting it True is not meaningful and is logged + ignored.
    @property
    def _position_active(self) -> bool:
        return self.position_active

    @_position_active.setter
    def _position_active(self, v: bool) -> None:
        if v:
            log.warning("%s: ignored external `_position_active = True` — "
                        "use submit_entry()", self.owner)
            return
        with self._lock:
            self._clear_identity()
            if self._state is not ModelState.CLOSED:
                log.info("%s: state %s→closed (external clear)",
                         self.owner, self._state.value)
                self._state = ModelState.CLOSED

    # ─────────────────────────────────────────────────────────────────
    # State machine
    # ─────────────────────────────────────────────────────────────────

    def _transition(self, src: ModelState, dst: ModelState) -> bool:
        """Logged state change. Caller holds `_lock`. Returns False (and
        logs) if the current state is not `src` — a transition lost a
        race; the caller must treat it as a no-op."""
        if self._state is not src:
            log.warning("%s: transition %s→%s rejected — state is %s",
                        self.owner, src.value, dst.value, self._state.value)
            return False
        self._state = dst
        log.info("%s: state %s→%s", self.owner, src.value, dst.value)
        return True

    def _clear_identity(self) -> None:
        """Drop all per-trade identity. Caller holds `_lock`."""
        self._active_osi = None
        self._active_trade_id = None
        self._active_direction = "long"
        self._entry_price = 0.0
        self._contracts = 0
        self._entry_epoch = 0.0

    # ─────────────────────────────────────────────────────────────────
    # Boot / shutdown
    # ─────────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Boot-time start. Loads weights, registers the owner with the
        allocator, starts the EOD watchdog, recovers any open position
        from the registry, then hands off to the subclass main loop."""
        if not self._enabled:
            print(f"[{self.owner.upper()}] scheduler: idle (not enabled)")
            return
        try:
            if not self._load_weights():
                print(f"[{self.owner.upper()}] scheduler: weight load FAILED "
                      f"— disabling")
                self._enabled = False
                return
        except Exception:
            traceback.print_exc()
            self._enabled = False
            return

        try:
            self._register_owner()
        except Exception:
            traceback.print_exc()
            print(f"[{self.owner.upper()}] WARN: allocator owner "
                  f"registration failed")

        # Reset the daily counter for the fresh session.
        self._entries_today = 0
        self._entries_today_date = dt.datetime.now(ET).date()

        self._start_eod_watchdog()

        # Crash recovery: adopt any open position the registry already
        # holds for this owner (process restarted mid-trade).
        try:
            self.reconstruct_on_boot()
        except Exception:
            traceback.print_exc()
            print(f"[{self.owner.upper()}] WARN: boot reconstruction failed; "
                  f"any orphan position needs manual handling")

        self._start_main_loop()
        self._on_started()

    def stop(self) -> None:
        with self._lock:
            self._session_started = False
        try:
            self._eod_stop.set()
        except Exception:
            pass
        self._stop_main_loop()

    # ─────────────────────────────────────────────────────────────────
    # Tick handlers — normalized signatures for every model
    # ─────────────────────────────────────────────────────────────────

    def on_stock_tick(self, price: float = 0.0, bid: float = 0.0,
                      ask: float = 0.0, ts_epoch: float = 0.0) -> None:
        """TSLA L1 quote. Args are optional so a no-arg caller (the
        legacy model001 wiring) and a 4-arg caller (model002 wiring)
        both work against the one signature."""
        if not self._tick_preamble():
            return
        now_epoch = ts_epoch or time.time()
        self._maybe_lazy_restore(now_epoch)
        try:
            self._strategy_on_stock_tick(price, bid, ask, now_epoch)
        except Exception:
            traceback.print_exc()

    def on_book_update(self, bid_levels, ask_levels,
                       ts_epoch: float) -> None:
        """TSLA L2 book update."""
        if not self._tick_preamble():
            return
        try:
            self._strategy_on_book_update(bid_levels, ask_levels,
                                          float(ts_epoch))
        except Exception:
            traceback.print_exc()

    def on_trade(self, size: int, signed: int, ts_epoch: float = 0.0) -> None:
        """TSLA trade print. `signed` is +size for a buy-aggressor trade,
        -size for a sell-aggressor trade."""
        if not self._tick_preamble():
            return
        try:
            self._strategy_on_trade(int(size), int(signed),
                                    float(ts_epoch) or time.time())
        except Exception:
            traceback.print_exc()

    def on_option_tick(self, osi: str, bid: float, ask: float) -> None:
        """Active option's L1 quote. Probes lazy-restore while idle,
        ticks the strategy's exit cascade, and fires `submit_exit`
        when it triggers."""
        if not self._enabled or not self._session_started:
            return
        now = time.time()
        if self._state is ModelState.CLOSED:
            self._maybe_lazy_restore(now)
        try:
            result = self._strategy_on_option_tick(osi, bid, ask)
        except Exception:
            traceback.print_exc()
            return
        if result and result.get("exit_reason"):
            # Throttle: option quotes arrive ~20Hz; a rejected close
            # would otherwise re-fire every 50ms and spam IBKR.
            if (self._last_failed_exit_at > 0
                    and (now - self._last_failed_exit_at) < self.EXIT_THROTTLE_S):
                return
            self.submit_exit(result, bid, ask)

    def _tick_preamble(self) -> bool:
        """Universal per-tick gate. Returns False to skip the tick."""
        if not self._enabled or not self._session_started:
            return False
        today = dt.datetime.now(ET).date()
        # Paper-mode daily reset. Idempotent within an ET date via an
        # in-memory cache, so this is a cheap fast-path on every tick
        # after the day's reset has run. Must precede start_session so
        # the budget reflects a clean state.
        try:
            from project003.services import paper_daily_reset as _pdr
            _pdr.maybe_reset(today)
        except Exception:
            pass
        # Keep the allocator's session_budget anchored to today — cheap,
        # idempotent, self-correcting if the process started mid-day.
        try:
            from project003.allocator import get_capital_allocator
            get_capital_allocator().start_session(today)
        except Exception:
            pass
        return True

    # ─────────────────────────────────────────────────────────────────
    # ENTRY — submit_entry: synchronous allocator round-trip
    # ─────────────────────────────────────────────────────────────────

    def submit_entry(self, direction: str, *, signal=None,
                     override_osi: Optional[str] = None,
                     override_bid: Optional[float] = None,
                     override_ask: Optional[float] = None,
                     bypass_halt: bool = False,
                     bypass_cap: bool = False,
                     operator: bool = False) -> bool:
        """Open a `direction` position. Synchronous: returns True only
        once the allocator confirms a fill and the strategy is armed.

        The CLOSED→INTENT transition is atomic under `_lock`, so a
        concurrent tick cannot double-fire — the second caller finds a
        non-CLOSED state and bails.

        `operator=True` marks an operator-driven entry (`force_entry`);
        in `test_mode` only operator entries are allowed — the model's
        own strategy signals are suppressed."""
        self._last_entry_refusal = ""
        if direction not in ("long", "short"):
            log.warning("%s: submit_entry bad direction %r",
                        self.owner, direction)
            self._last_entry_refusal = f"bad_direction:{direction!r}"
            return False
        if self._test_mode and not operator:
            log.info("%s: auto-entry suppressed (test_mode)", self.owner)
            self._refuse_entry(signal, "test_mode_auto_entry_suppressed")
            return False
        if self._mode_swap_in_progress():
            self._refuse_entry(signal, "mode_swap_in_progress")
            return False
        if not bypass_halt and self._is_halted():
            self._refuse_entry(signal, "trading_halted")
            return False
        # Panic is system-engaged (e.g. orphan position observed); no
        # bypass — operator force_entry also refused. Operator must
        # call /api/system/panic/clear after reviewing the incident
        # log before any entry can fire.
        if self._is_panicked():
            self._refuse_entry(signal, "panic_mode")
            return False
        gate_reason = self._entry_gate(signal, direction)
        if gate_reason:
            self._refuse_entry(signal, gate_reason)
            return False

        self._roll_daily_cap()

        # CLOSED→INTENT + daily-cap claim, atomically.
        with self._lock:
            if self._state is not ModelState.CLOSED:
                self._last_entry_refusal = (
                    f"already_active:{self._state.value}")
                return False
            if (not bypass_cap and self.max_daily_entries
                    and self._entries_today >= self.max_daily_entries):
                log.warning("%s: entry refused — daily cap (%d/%d)",
                            self.owner, self._entries_today,
                            self.max_daily_entries)
                self._refuse_entry(signal, "daily_cap")
                return False
            self._state = ModelState.INTENT
            self._entries_today += 1
            log.info("%s: state closed→intent", self.owner)

        cap_charged = True
        try:
            picked = self._resolve_option(
                direction, override_osi, override_bid, override_ask,
            )
            if picked is None:
                self._refund_entry("no_option", signal, cap_charged)
                return False
            osi, bid, ask = picked

            trade_id = f"{self.owner_short}_{uuid.uuid4().hex[:8]}"
            ctx = self._pre_entry_record(
                signal, direction, osi, bid, ask, trade_id,
            ) or {}
            want_pct, cap = self._sizing_overrides()

            from project003.allocator import get_capital_allocator
            allocator = get_capital_allocator()
            mode_label = "PAPER" if self._paper_mode else "LIVE"
            print(f"[{self.owner.upper()}] {mode_label} ENTRY: "
                  f"{direction.upper()} {osi}")
            result = allocator.submit_entry(
                owner=self.owner, direction=direction, trade_id=trade_id,
                osi_symbol=osi, bid=bid, ask=ask,
                want_pct=want_pct, min_pct=self.min_pct, contracts_cap=cap,
            )

            if not result.success or result.contracts_filled <= 0:
                reason = result.error or "entry_zero_fill"
                print(f"[{self.owner.upper()}] {mode_label} ENTRY refused: "
                      f"{reason} (want_pct={want_pct} cap={cap} "
                      f"pool=${result.pool_at_request:,.2f} "
                      f"available=${result.available_at_request:,.2f})")
                self._refund_entry(reason, signal, cap_charged)
                return False

            # Confirmed fill — commit identity and go OPEN.
            with self._lock:
                if self._state is not ModelState.INTENT:
                    # Should be impossible (only this call moves out of
                    # INTENT) but guard anyway.
                    log.error("%s: post-fill state is %s, not INTENT",
                              self.owner, self._state.value)
                self._active_osi = result.osi_symbol or osi
                self._active_trade_id = trade_id
                self._active_direction = direction
                self._entry_price = float(result.avg_fill_price)
                self._contracts = int(result.contracts_filled)
                self._entry_epoch = time.time()
                self._state = ModelState.OPEN
                log.info("%s: state intent→open (osi=%s x%d @ $%.4f "
                         "trade_id=%s)", self.owner, self._active_osi,
                         self._contracts, self._entry_price, trade_id)

            # Arm the model-specific strategy (cascade tracker, recorder,
            # trade-log row, broker stop). A failure here is the
            # worst-case — a live IBKR position with no exit logic — so
            # `_handle_arm_failure` flattens it.
            try:
                self._arm_strategy(signal, direction, result, ctx)
            except Exception:
                traceback.print_exc()
                self._handle_arm_failure(result)
                return False
            return True

        except Exception:
            # Pre-allocator setup raised, or an unexpected failure after.
            traceback.print_exc()
            with self._lock:
                if self._state is ModelState.INTENT:
                    self._state = ModelState.CLOSED
                    if cap_charged and self._entries_today > 0:
                        self._entries_today -= 1
                    log.info("%s: state intent→closed (entry exception)",
                             self.owner)
            return False

    def _refuse_entry(self, signal, reason: str) -> None:
        """Record the refusal reason (so `force_entry` / the route layer
        can surface WHY to the operator) and notify the subclass hook."""
        self._last_entry_refusal = reason
        try:
            self._on_entry_refused(signal, reason)
        except Exception:
            traceback.print_exc()

    def _refund_entry(self, reason: str, signal,
                      cap_charged: bool) -> None:
        """Entry refused/failed before OPEN. Roll INTENT→CLOSED, refund
        the daily-cap slot on transient reasons, and notify the
        subclass (hypothetical log etc.)."""
        is_transient = any(r in (reason or "")
                           for r in TRANSIENT_REFUND_REASONS)
        with self._lock:
            if self._state is ModelState.INTENT:
                self._state = ModelState.CLOSED
                log.info("%s: state intent→closed (refused: %s)",
                         self.owner, reason)
            if cap_charged and is_transient and self._entries_today > 0:
                self._entries_today -= 1
                log.info("%s: daily-cap refunded (transient: %s) → %d/%d",
                         self.owner, reason, self._entries_today,
                         self.max_daily_entries)
        self._refuse_entry(signal, reason)

    def _handle_arm_failure(self, result) -> None:
        """`_arm_strategy` raised after a confirmed fill. The position
        is LIVE at IBKR with no exit logic — page CRIT and flatten it
        with a market order. On a confirmed flatten we go CLOSED; if the
        flatten also fails the trade stays OPEN and the stuck-exit retry
        machinery takes over."""
        osi = self._active_osi
        try:
            from project003 import reliability as _rel
            _rel.alert(
                "CRIT", f"{self.owner}_arm_failed",
                f"{self.owner} fill confirmed but strategy arming failed "
                f"— position is live at IBKR with no exit logic; "
                f"emergency-flattening",
                trade_id=self._active_trade_id, osi_symbol=osi,
                contracts=self._contracts, entry_price=self._entry_price,
            )
        except Exception:
            pass
        print(f"[{self.owner.upper()}] EMERGENCY FLATTEN after arm failure: "
              f"{osi} x{self._contracts}")
        try:
            from project003.allocator import get_capital_allocator
            entry = float(self._entry_price or 0.0)
            exit_result = get_capital_allocator().submit_exit(
                owner=self.owner, osi_symbol=osi,
                bid=entry * 0.9, ask=entry * 1.1,
                exit_reason="arm_failed_emergency_flatten",
                entry_price=entry, exit_pct=100.0, execution_style="market",
            )
            if exit_result.success and exit_result.contracts_filled >= self._contracts:
                with self._lock:
                    self._clear_identity()
                    if self._state in (ModelState.OPEN, ModelState.INTENT):
                        self._state = ModelState.CLOSED
                        log.info("%s: state →closed (emergency flatten ok)",
                                 self.owner)
                return
        except Exception:
            traceback.print_exc()
        # Flatten failed — leave the trade OPEN so the retry machinery
        # and the operator page keep working on it.
        with self._lock:
            if self._state is ModelState.INTENT:
                self._state = ModelState.OPEN
        self._mark_stuck("arm_failed_flatten_failed", None)

    # ─────────────────────────────────────────────────────────────────
    # EXIT — submit_exit: synchronous allocator round-trip
    # ─────────────────────────────────────────────────────────────────

    def submit_exit(self, result: dict, bid: float, ask: float, *,
                    exit_pct: float = 100.0,
                    execution_style: str = "limit") -> bool:
        """Close (or partially cut) the open position. Synchronous.

        Full fill → OPEN/PENDING_SELL → CLOSED.
        Partial/zero fill → back to OPEN, escalation counters bumped, a
        timer-based retry scheduled.

        Returns True only on a confirmed full close."""
        exit_reason = (result or {}).get("exit_reason", "") or "exit"

        # OPEN→PENDING_SELL, atomically, with the throttle + sanity gate.
        with self._lock:
            if self._state is not ModelState.OPEN:
                return False
            if (self._last_failed_exit_at > 0
                    and (time.time() - self._last_failed_exit_at)
                    < self.EXIT_THROTTLE_S):
                return False
            if self._contracts <= 0 or not self._active_osi:
                return False
            osi = self._active_osi
            entry_price = self._entry_price
            contracts = self._contracts
            self._state = ModelState.PENDING_SELL
            log.info("%s: state open→pending_sell (%s exit_pct=%.1f)",
                     self.owner, exit_reason, exit_pct)

        snapshot = None
        try:
            # Subclass pre-exit (model001 pauses the broker disaster
            # stop so IBKR doesn't reject the cascade SELL with err 202).
            try:
                snapshot = self._before_exit(result, exit_pct)
            except Exception:
                traceback.print_exc()

            style = execution_style

            from project003.allocator import get_capital_allocator
            mode_label = "PAPER" if self._paper_mode else "LIVE"
            print(f"[{self.owner.upper()}] Firing {mode_label} exit via "
                  f"allocator: {osi} x{contracts} ({exit_reason} "
                  f"pct={exit_pct:.0f} style={style})")
            exit_result = get_capital_allocator().submit_exit(
                owner=self.owner, osi_symbol=osi, bid=float(bid),
                ask=float(ask), exit_reason=exit_reason,
                entry_price=entry_price, exit_pct=exit_pct,
                execution_style=style,
            )

            target_qty = (contracts if exit_pct >= 100.0
                          else max(1, int(round(contracts * exit_pct / 100.0))))
            full = (exit_result.success
                    and exit_result.contracts_filled >= target_qty)

            if not full:
                self._record_exit_failure(exit_result, exit_reason)
                with self._lock:
                    if self._state is ModelState.PENDING_SELL:
                        self._state = ModelState.OPEN
                        log.info("%s: state pending_sell→open (exit "
                                 "incomplete)", self.owner)
                try:
                    self._after_exit_failed(result, exit_pct, snapshot)
                except Exception:
                    traceback.print_exc()
                # No retry. The broker layer already fell back to a
                # market order; if even that didn't fill, the operator
                # needs to act (use force-exit / close_all). An auto-
                # retry loop here was the root of the 2026-05-15
                # stacked-sell cascade.
                return False

            # ── Confirmed full(-enough) fill ──
            with self._lock:
                self._failed_exit_count = 0
                self._stuck_exit_reason = ""
                self._last_failed_exit_at = 0.0

            try:
                self._on_exit_confirmed(exit_result, result, bid, ask,
                                        exit_pct)
            except Exception:
                # Bookkeeping raised AFTER a confirmed broker close. The
                # position IS gone at IBKR — do NOT revert to OPEN (that
                # would re-fire a SELL against nothing). Log and proceed
                # to close-out.
                traceback.print_exc()
                try:
                    from project003 import reliability as _rel
                    _rel.alert(
                        "CRIT", f"{self.owner}_exit_bookkeeping",
                        f"{self.owner} exit confirmed at IBKR but "
                        f"post-close bookkeeping raised — manual reconcile "
                        f"of analytics may be needed",
                        trade_id=self._active_trade_id, osi_symbol=osi,
                    )
                except Exception:
                    pass

            if exit_pct >= 100.0:
                try:
                    self._mark_closed()
                except Exception:
                    traceback.print_exc()
                with self._lock:
                    self._clear_identity()
                    if self._state is ModelState.PENDING_SELL:
                        self._state = ModelState.CLOSED
                        log.info("%s: state pending_sell→closed", self.owner)
            else:
                # Partial cut — position stays alive with the remainder.
                with self._lock:
                    filled = int(exit_result.contracts_filled)
                    self._contracts = max(0, self._contracts - filled)
                    if self._state is ModelState.PENDING_SELL:
                        if self._contracts <= 0:
                            self._clear_identity()
                            self._state = ModelState.CLOSED
                            log.info("%s: state pending_sell→closed "
                                     "(partial drained position)", self.owner)
                        else:
                            self._state = ModelState.OPEN
                            log.info("%s: state pending_sell→open "
                                     "(partial cut, %d remaining)",
                                     self.owner, self._contracts)
            return True

        except Exception:
            # An exception around the broker call. We don't know if the
            # SELL landed — treat as stuck, stay safe (do NOT close out),
            # revert to OPEN so the retry machinery + next tick can act.
            traceback.print_exc()
            with self._lock:
                if self._state is ModelState.PENDING_SELL:
                    self._state = ModelState.OPEN
            self._mark_stuck("submit_exit_exception", snapshot)
            try:
                self._after_exit_failed(result, exit_pct, snapshot)
            except Exception:
                traceback.print_exc()
            return False

    def _record_exit_failure(self, exit_result, exit_reason: str) -> None:
        """Exit returned partial/zero. Records observability state and
        alerts the operator once. The model layer no longer schedules
        retries — the broker layer's limit-then-market path is
        responsible for recovering an exit; if it failed too, an
        operator needs to act."""
        with self._lock:
            self._last_failed_exit_at = time.time()
            self._failed_exit_count += 1
            count = self._failed_exit_count
            self._stuck_exit_reason = (
                f"filled={exit_result.contracts_filled}/{self._contracts} "
                f"err={exit_result.error or 'partial'}"
            )
        print(f"[{self.owner.upper()}] CRIT exit incomplete: filled "
              f"{exit_result.contracts_filled}/{self._contracts} "
              f"reason={exit_reason} (failed_count={count}) — position "
              f"remains LIVE at IBKR")
        # Alert on the first failure (operator should investigate).
        # Subsequent failures of the same trade are still logged but
        # don't re-alert — one page per stuck exit is enough.
        if count == 1:
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "CRIT", f"{self.owner}_exit_failed",
                    f"{self.owner} exit failed "
                    f"(reason={exit_reason!r}) — broker-side market "
                    f"fallback did not complete. Position remains LIVE "
                    f"at IBKR. Operator: use /api/system/close_all or "
                    f"force-exit again.",
                    trade_id=self._active_trade_id,
                    osi_symbol=self._active_osi,
                )
            except Exception:
                traceback.print_exc()

    def _mark_stuck(self, reason: str, snapshot) -> None:
        """Generic stuck-exit bookkeeping for the exception paths."""
        with self._lock:
            self._last_failed_exit_at = time.time()
            self._failed_exit_count += 1
            self._stuck_exit_reason = reason
            count = self._failed_exit_count
        log.warning("%s: exit stuck (count=%d reason=%s)",
                    self.owner, count, reason)
        if count == 1:
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "CRIT", f"{self.owner}_exit_stuck",
                    f"{self.owner} exit raised exception "
                    f"(reason={reason!r}) — position may remain LIVE. "
                    f"Operator: check IBKR + use /api/system/close_all.",
                    trade_id=self._active_trade_id,
                    osi_symbol=self._active_osi,
                )
            except Exception:
                traceback.print_exc()

    # ─────────────────────────────────────────────────────────────────
    # Restart recovery — the registry is the single source of position
    # identity, so a mid-trade restart can never wedge the model.
    # ─────────────────────────────────────────────────────────────────

    def reconstruct_on_boot(self) -> None:
        """Adopt any open position the registry holds for this owner.
        Held under `_lock` across the read + commit so a racing first
        tick cannot double-fire."""
        try:
            from project003.positions import get_open_positions
            rows = get_open_positions() or []
        except Exception:
            log.exception("%s: positions registry read failed", self.owner)
            return
        row = next((r for r in rows
                    if (r.get("owner") or "") == self.owner), None)
        if row is None:
            return
        self._adopt_position(row, source="boot")

    def _maybe_lazy_restore(self, now_epoch: float) -> None:
        """Runtime equivalent of `reconstruct_on_boot` — throttled probe
        while idle, so a position that lands in the registry AFTER boot
        (e.g. a mid-day fix-deploy) is still adopted."""
        if self._state is not ModelState.CLOSED:
            return
        if (now_epoch - self._last_lazy_restore_probe) < 10.0:
            return
        self._last_lazy_restore_probe = now_epoch
        try:
            self.reconstruct_on_boot()
        except Exception:
            traceback.print_exc()

    def _adopt_position(self, row: dict, source: str) -> None:
        """Rebuild OPEN state from a registry row + re-arm the strategy.
        Held under `_lock` with a re-check so a concurrent entry can't
        race."""
        osi = row.get("osi_symbol") or ""
        qty = int(row.get("qty", 0) or 0)
        avg = float(row.get("avg_price", 0.0) or 0.0)
        if not osi or qty <= 0 or avg <= 0:
            log.error("%s: %s reconstruction refused — bad row %r",
                      self.owner, source, row)
            return
        entry_epoch = (self._parse_opened_at(row.get("opened_at"))
                       or time.time())
        with self._lock:
            if self._state is not ModelState.CLOSED:
                return
            self._active_osi = osi
            self._active_trade_id = row.get("trade_id") or "recovered"
            self._active_direction = self._infer_direction(row)
            self._entry_price = avg
            self._contracts = qty
            self._entry_epoch = entry_epoch
            self._state = ModelState.OPEN
            log.info("%s: state closed→open (%s recovery: %s x%d @ $%.4f)",
                     self.owner, source, osi, qty, avg)
        try:
            self._rearm_strategy_on_recovery(row)
        except Exception:
            traceback.print_exc()
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "HIGH", f"{self.owner}_recovery_rearm_failed",
                    f"{self.owner} adopted an open registry position but "
                    f"strategy re-arm failed — exit logic may be degraded",
                    osi_symbol=osi, contracts=qty,
                    trade_id=self._active_trade_id,
                )
            except Exception:
                pass
        print(f"[{self.owner.upper()}] RECONSTRUCTION ({source}): adopted "
              f"{osi} x{qty} @ ${avg:.4f} dir={self._active_direction} "
              f"trade_id={self._active_trade_id}")

    @staticmethod
    def _parse_opened_at(opened_at) -> Optional[float]:
        if opened_at is None:
            return None
        if isinstance(opened_at, (int, float)):
            return float(opened_at)
        if isinstance(opened_at, str):
            try:
                return dt.datetime.fromisoformat(opened_at).timestamp()
            except Exception:
                return None
        return None

    # ─────────────────────────────────────────────────────────────────
    # EOD watchdog — wall-clock force-close past `force_exit_min`
    # ─────────────────────────────────────────────────────────────────

    def _start_eod_watchdog(self) -> None:
        self._eod_stop.clear()
        self._eod_thread = threading.Thread(
            target=self._eod_watchdog_loop, daemon=True,
            name=f"{self.owner}-eod-watchdog",
        )
        self._eod_thread.start()

    def _eod_watchdog_loop(self) -> None:
        """Independent wall-clock thread — force-closes an open position
        past `force_exit_min`. Polls every 30s; doesn't depend on tick
        flow (option quotes thin out near the close)."""
        try:
            while not self._eod_stop.wait(30.0):
                try:
                    self._eod_watchdog_tick()
                except Exception:
                    traceback.print_exc()
        except Exception:
            traceback.print_exc()
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "CRIT", f"{self.owner}_eod_watchdog_died",
                    f"{self.owner} EOD watchdog thread exited — wall-clock "
                    f"force-close is no longer guaranteed",
                )
            except Exception:
                pass

    def _eod_watchdog_tick(self) -> None:
        # Harness mode disables the EOD wall-clock so afternoon stress
        # tests aren't killed seconds after they open a position.
        if os.getenv("MH_TEST_HARNESS") == "1":
            return
        if self._state is not ModelState.OPEN:
            return
        if self._mins_since_open() < self.force_exit_min:
            return
        osi = self._active_osi
        if not osi:
            return
        bid, ask = self._latest_option_quote(osi)
        option_mid = ((bid + ask) / 2.0 if (bid > 0 and ask > 0)
                      else float(self._entry_price or 0.0))
        if option_mid <= 0:
            return
        try:
            result = self._strategy_force_close(option_mid)
        except Exception:
            traceback.print_exc()
            return
        if result is not None:
            print(f"[{self.owner.upper()}] EOD watchdog force-close "
                  f"({self._mins_since_open():.0f} min since open)")
            self.submit_exit(result, bid, ask)

    @staticmethod
    def _latest_option_quote(osi: str) -> tuple[float, float]:
        """Most recent (bid, ask) for `osi` from market_stream, or
        (0, 0) if unavailable."""
        try:
            from project003.data import market_stream
            with market_stream._option_quotes_lock:
                q = market_stream._option_quotes.get(osi, {}) or {}
            return float(q.get("bid", 0) or 0), float(q.get("ask", 0) or 0)
        except Exception:
            return 0.0, 0.0

    # ─────────────────────────────────────────────────────────────────
    # Shared helpers
    # ─────────────────────────────────────────────────────────────────

    def _roll_daily_cap(self) -> None:
        today = dt.datetime.now(ET).date()
        with self._lock:
            if self._entries_today_date != today:
                self._entries_today = 0
                self._entries_today_date = today

    def _sizing_overrides(self) -> tuple[Optional[float], Optional[int]]:
        """Effective (want_pct, contracts_cap) for the allocator call.
        Subclasses can override (e.g. model001's LIVE_MAX_TICKET_USD cap)."""
        return self.want_pct, self.contracts_cap

    def _is_halted(self) -> bool:
        """System-wide kill switch — both models read model001's
        TRADING_HALTED flag (persisted across restarts)."""
        try:
            from project003.models.series_00.model001 import config as _m1cfg
            return bool(getattr(_m1cfg, "TRADING_HALTED", False))
        except Exception:
            return False

    def _is_panicked(self) -> bool:
        """System has engaged panic mode (e.g. orphan position) and
        will refuse every entry until the operator explicitly clears
        it via /api/system/panic/clear. See services/panic.py."""
        try:
            from project003.services.panic import is_panicked
            return bool(is_panicked())
        except Exception:
            return False

    @staticmethod
    def _mode_swap_in_progress() -> bool:
        try:
            from project003.services.mode_swap import is_mode_swap_in_progress
            return bool(is_mode_swap_in_progress())
        except Exception:
            return False

    @staticmethod
    def _session_open_epoch(now_epoch: Optional[float] = None) -> float:
        """Epoch of today's 9:30 ET open."""
        now_et = dt.datetime.now(ET)
        open_et = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
        return open_et.timestamp()

    def _mins_since_open(self, now_epoch: Optional[float] = None) -> float:
        now = now_epoch if now_epoch else time.time()
        return (now - self._session_open_epoch()) / 60.0

    def _pick_best_option(self, direction: str,
                          override_osi: Optional[str],
                          override_bid: Optional[float],
                          override_ask: Optional[float]
                          ) -> Optional[tuple[str, float, float]]:
        """Default option resolution — honour an explicit override, else
        pick market_stream's pre-armed best_long / best_short."""
        if (override_osi and override_bid is not None
                and override_ask is not None):
            bid = float(override_bid)
            ask = float(override_ask)
            if not override_osi or bid <= 0 or ask <= 0:
                return None
            return override_osi, bid, ask
        try:
            from project003.data import market_stream
            state = market_stream.get_state()
        except Exception:
            log.exception("%s: market_stream read failed", self.owner)
            return None
        best = state.get("best_long" if direction == "long" else "best_short")
        if not best:
            log.warning("%s: no %s option in market_stream state",
                        self.owner, direction)
            return None
        if isinstance(best, dict):
            osi = best.get("osi_symbol")
            bid = float(best.get("bid", 0) or 0)
            ask = float(best.get("ask", 0) or 0)
        else:
            osi = getattr(best, "osi_symbol", None)
            bid = float(getattr(best, "bid", 0) or 0)
            ask = float(getattr(best, "ask", 0) or 0)
        if not osi or bid <= 0 or ask <= 0:
            log.warning("%s: invalid %s option osi=%s bid=%s ask=%s",
                        self.owner, direction, osi, bid, ask)
            return None
        return osi, bid, ask

    # ─────────────────────────────────────────────────────────────────
    # Status
    # ─────────────────────────────────────────────────────────────────

    def status_dict(self) -> dict:
        """Common status shape for /api/<model>/status. Subclasses
        extend via `_status_extra()`."""
        try:
            from project003.allocator import get_capital_allocator
            pool = get_capital_allocator().pool()
        except Exception:
            pool = 0.0
        with self._lock:
            base = {
                "enabled": self._enabled,
                "paper_mode": self._paper_mode,
                "test_mode": self._test_mode,
                "session_started": self._session_started,
                "state": self._state.value,
                "position_active": self.position_active,
                "active_osi": self._active_osi,
                "active_trade_id": self._active_trade_id,
                "active_direction": self._active_direction,
                "contracts": self._contracts,
                "entry_price": self._entry_price,
                "entry_epoch": self._entry_epoch,
                "paper_bp": float(pool),
                "entries_today": self._entries_today,
                "failed_exit_count": self._failed_exit_count,
                "stuck_exit_reason": self._stuck_exit_reason,
                "last_failed_exit_at": self._last_failed_exit_at,
            }
        try:
            base.update(self._status_extra())
        except Exception:
            traceback.print_exc()
        return base

    # ─────────────────────────────────────────────────────────────────
    # Strategy hooks — subclasses implement these. The base never reads
    # market data, never scores, never builds a cascade. It only calls.
    # ─────────────────────────────────────────────────────────────────

    @abstractmethod
    def _load_weights(self) -> bool:
        """Load model weights / feature extractors. Return False to
        disable the model on a load failure."""

    @abstractmethod
    def _register_owner(self) -> None:
        """Register this model's capital policy with the allocator
        (and, for models that own it, call `allocator.initialize`)."""

    @abstractmethod
    def _arm_strategy(self, signal, direction: str, result, ctx: dict
                      ) -> None:
        """Fill confirmed, state is OPEN. Build the exit cascade, the
        trade recorder, the trade-log row, the broker disaster stop.
        MUST raise on failure — the base then emergency-flattens."""

    @abstractmethod
    def _strategy_on_option_tick(self, osi: str, bid: float, ask: float
                                 ) -> Optional[dict]:
        """Feed the active option's quote to the exit cascade. Return an
        exit-trigger dict (`{"exit_reason": ...}`) when the cascade
        fires, else None. The base then calls `submit_exit`."""

    @abstractmethod
    def _strategy_force_close(self, option_mid: float) -> Optional[dict]:
        """EOD / operator force-close — return an exit-trigger dict in
        the same shape as `_strategy_on_option_tick`."""

    @abstractmethod
    def _rearm_strategy_on_recovery(self, row: dict) -> None:
        """A position was adopted from the registry on boot/lazy-restore.
        Rebuild the exit cascade so it can manage the trade through."""

    @abstractmethod
    def _mark_closed(self) -> None:
        """A full close was confirmed at IBKR. Mark the cascade closed
        so it stops firing on later ticks; finalize engine state."""

    @abstractmethod
    def _on_exit_confirmed(self, exit_result, result: dict, bid: float,
                           ask: float, exit_pct: float) -> None:
        """A close (full or partial) was confirmed. Do the strategy-side
        accounting: P&L log, trade-log close, recorder finalize, paper-BP
        sync."""

    # ── Hooks with safe defaults ─────────────────────────────────────

    def _strategy_on_stock_tick(self, price: float, bid: float, ask: float,
                                ts_epoch: float) -> None:
        """TSLA L1 tick. Default no-op. model001 runs its windowed entry
        scan here; model002 maintains price history here."""

    def _strategy_on_book_update(self, bid_levels, ask_levels,
                                 ts_epoch: float) -> None:
        """TSLA L2 tick. Default no-op. model002 scores XGB here."""

    def _strategy_on_trade(self, size: int, signed: int,
                           ts_epoch: float) -> None:
        """TSLA trade print. Default no-op. model002 feeds its
        BookFeatureExtractor trade history here."""

    def _resolve_option(self, direction: str,
                        override_osi: Optional[str],
                        override_bid: Optional[float],
                        override_ask: Optional[float]
                        ) -> Optional[tuple[str, float, float]]:
        """(osi, bid, ask) for the entry. Default: market_stream's
        pre-armed best option."""
        return self._pick_best_option(direction, override_osi,
                                      override_bid, override_ask)

    def _pre_entry_record(self, signal, direction: str, osi: str,
                          bid: float, ask: float, trade_id: str) -> dict:
        """Runs after the option is resolved and the trade_id is minted,
        but BEFORE the allocator call. Returns a context dict passed
        through to `_arm_strategy`. Default: empty context. model001
        builds its TradeRecorder + the entry-decision audit row here."""
        return {}

    def _on_entry_refused(self, signal, reason: str) -> None:
        """Entry refused/failed before OPEN. Default: log. model001
        records a hypothetical-trade row."""
        log.warning("%s: entry refused (%s)", self.owner, reason)

    def _before_exit(self, result: dict, exit_pct: float):
        """Runs just before the allocator exit call. Returns an opaque
        snapshot passed to `_after_exit_failed`. Default: None. model001
        pauses the broker disaster stop here (and records the exit
        signal on the audit trail)."""
        return None

    def _after_exit_failed(self, result: dict, exit_pct: float,
                           snapshot) -> None:
        """An exit attempt failed; state is back to OPEN. Default no-op.
        model001 restores the broker stop and re-opens its cascade."""

    def _infer_direction(self, row: dict) -> str:
        """Direction for a position adopted from the registry. Default
        'long'. model002 reads the OSI option-type letter."""
        return "long"

    def _entry_gate(self, signal, direction: str) -> Optional[str]:
        """Last model-specific gate before an entry is submitted. Return
        a refusal reason string to block the entry, or None to allow it.
        Default: allow. model001 enforces its daily-loss circuit breaker
        here."""
        return None

    def _status_extra(self) -> dict:
        """Subclass-specific status fields merged into `status_dict()`."""
        return {}

    def _start_main_loop(self) -> None:
        """Start any model-specific background loop (model001's
        time-state-machine thread). Default no-op."""

    def _stop_main_loop(self) -> None:
        """Stop the model-specific background loop. Default no-op."""

    def _on_started(self) -> None:
        """Final boot hook — flip `_session_started`, print the banner.
        Default: just mark the session started."""
        self._session_started = True
