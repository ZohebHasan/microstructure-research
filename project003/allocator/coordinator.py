"""Central capital allocator — single source of truth for capital
distribution across all trading models.

Architecture (Option A — Allocator as broker proxy):

  Models do NOT call broker.services.execute_entry / execute_exit
  directly. They call this allocator's submit_entry / submit_exit
  methods. The allocator handles capital accounting AND routes the
  call to the broker layer, ensuring the two stay in sync.

  Each model identifies itself by `owner` string ("model001", "model002",
  ...). The allocator tracks each owner's reservations + active claims
  and computes per-owner availability on demand.

Capital state in the allocator:

  pool         — current settled cash (real from IBKR in live mode, or
                 tracked-in-process in paper mode). The "amount that
                 can be deployed today."
  unsettled    — sum of pending T+1 proceeds from today's closed trades
                 (live mode only). Counts toward total wealth but does
                 NOT count toward today's deployable pool.
  claims       — dict {owner: ClaimRecord} of capital currently tied up
                 in an open position
  reservations — dict {owner: ReservationRecord} of capital pre-claimed
                 for a future trade (e.g. model001's entry window)

Distribution rule:

  available_for(owner) = pool − sum(other claims) − sum(other reservations)

  Each owner takes their `want_pct` of the pool, capped by available. If
  the cap is below `min_pct`, the request is refused so the caller can
  decide to skip the trade.

Crash safety: on startup, the allocator reconstructs claims from the
position registry. If a process dies mid-trade, claims aren't lost.
"""
from __future__ import annotations

import datetime as dt
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Optional
from zoneinfo import ZoneInfo

from project003.allocator.types import (
    ClaimRecord, ReservationRecord, OwnerProfile,
    EntryResult, ExitResult,
)
from project003.allocator.owners import resolve_effective_policy
from project003.allocator.sizing import (
    apply_contracts_cap,
    apply_contracts_floor,
    compute_approved_dollars,
    compute_target_dollars,
    contracts_from_dollars,
    premium_per_contract,
)

log = logging.getLogger("capital_allocator")
ET = ZoneInfo("America/New_York")












class CapitalAllocator:
    """Central capital coordinator. One instance per process."""

    def __init__(self):
        self._lock = threading.RLock()
        # Capital state
        self._paper_mode = True
        self._pool = 5000.0          # settled cash (paper default starting bp)
        self._unsettled = 0.0        # pending T+1 proceeds (live mode only)
        # Tracking
        self._claims: dict[str, ClaimRecord] = {}
        self._reservations: dict[str, ReservationRecord] = {}
        # Per-owner policy registry (registered at startup)
        self._owners: dict[str, OwnerProfile] = {}
        # Session state — frozen at morning open, governs all sizing
        # for the day. Live SettledCash (self._pool) is only a hard
        # refuse guard, not a sizing input.
        self._session_budget: float = 0.0
        self._session_date: Optional[dt.date] = None
        # Migration alert: triggered when session_budget crosses
        # $40k, signaling time to move from cash → margin account.
        self._migration_alert_threshold: float = 40_000.0
        self._migration_alert_active: bool = False
        # IBKR sync state
        self._last_ibkr_sync_epoch: float = 0.0
        self._ibkr_sync_interval_s: float = 30.0   # re-query settled cash every 30s

    # ── Mode + bootstrap ────────────────────────────────────────────────

    def initialize(self, *, paper_mode: bool):
        """Called once at process start. Resets state and syncs IBKR.

        `_pool` is synced from the broker's SettledCash in both modes —
        the paper account has its own real settled-cash balance, queried
        over the paper gateway exactly as the cash account is over the
        live gateway. `paper_mode` only records which mode we're in for
        status reporting; it no longer changes any capital behaviour.
        """
        with self._lock:
            self._paper_mode = bool(paper_mode)
            self._claims.clear()
            self._reservations.clear()
            self._unsettled = 0.0
            self._sync_settled_cash_from_ibkr_locked()
            mode = "PAPER" if paper_mode else "LIVE"
            print(f"[ALLOCATOR] Initialized {mode} mode, pool=${self._pool:,.2f}")
        # Reconstruct claims from any open positions in the registry
        self._reconstruct_claims_from_registry()

    @property
    def paper_mode(self) -> bool:
        return self._paper_mode

    def _sync_settled_cash_from_ibkr_locked(self):
        """Pull SettledCash from IBKR. Caller holds lock.

        Cash-account rule: only SettledCash is safe to deploy without
        risking a Good Faith Violation if today's position is closed
        intraday. NetLiq and TotalCashValue both include unsettled
        proceeds and must never be used as the pool.

        Paper-mode cap: in paper mode, `_pool` is clamped to
        `config.SHARED_PAPER_CAPITAL` so each day's test run uses at
        most the fixed daily budget regardless of how much paper cash
        IBKR actually holds. The cap is a self-imposed ceiling — the
        IBKR paper account's balance is untouched.
        """
        try:
            from project003.broker.services import get_settled_cash
            value = float(get_settled_cash())
            if value > 0:
                if self._paper_mode:
                    from project003 import config as _cfg
                    cap = float(getattr(_cfg, "SHARED_PAPER_CAPITAL",
                                         5000.0))
                    value = min(value, cap)
                self._pool = value
                self._last_ibkr_sync_epoch = time.time()
        except Exception:
            log.exception("settled-cash sync failed")

    def _maybe_sync_ibkr(self):
        """Periodically refresh from IBKR. Called from public APIs.

        F-AC-009: the IBKR settled-cash query is a network round-trip
        (worst-case 30s on a hung gateway). Doing it under self._lock
        stalls every other allocator caller — submit_entry, available_for,
        status all queue behind it. Splits into "decide if a sync is due"
        under the lock + "actually call IBKR" outside the lock + "publish
        result" back under the lock. Per-thread inflight guard prevents
        a stampede of concurrent syncs.

        Runs in both modes — `get_settled_cash` queries whichever
        gateway is active (paper account on 4002, cash on 4001), so
        `_pool` always tracks the real broker balance."""
        now = time.time()
        with self._lock:
            if now - self._last_ibkr_sync_epoch < self._ibkr_sync_interval_s:
                return
            if getattr(self, "_ibkr_sync_inflight", False):
                return
            self._ibkr_sync_inflight = True
            # Stamp BEFORE the call so other threads don't queue up while
            # we're in flight (the actual data lands in `_pool` post-call).
            self._last_ibkr_sync_epoch = now
        try:
            # Do the IBKR call without holding our lock.
            from project003.broker.services import get_settled_cash
            new_pool = float(get_settled_cash())
            with self._lock:
                # F-AC-010 (2026-05-15): `get_settled_cash()` returns
                # 0.0 on ANY failure (circuit-breaker open, timeout,
                # etc.) — accepting 0 would destroy `_pool` for the
                # rest of the session and refuse every entry with
                # `insufficient_settled_cash`. Only accept STRICTLY
                # positive values; a 0 or negative reply is treated
                # as "no data, keep previous value".
                if new_pool > 0:
                    if self._paper_mode:
                        from project003 import config as _cfg
                        cap = float(getattr(_cfg, "SHARED_PAPER_CAPITAL",
                                             5000.0))
                        new_pool = min(new_pool, cap)
                    self._pool = new_pool
        except Exception:
            # Don't let an IBKR hiccup mark the sync as broken — next
            # tick will retry. Just clear the inflight flag.
            pass
        finally:
            with self._lock:
                self._ibkr_sync_inflight = False

    def _reconstruct_claims_from_registry(self):
        """On startup, recreate claims from open positions in the registry.

        H7 (2026-05-13 audit): `_claims` is keyed by owner only — the
        design assumes one open position per owner. If the registry has
        multiple open rows for the same owner (e.g. a partial close
        left a phantom row, or two trades got persisted before a crash),
        the original implementation silently overwrote the first claim
        with the second. The lost claim then became invisible to all
        accounting paths.

        Now: hard-fail with a CRIT alert if we detect duplicate-owner
        rows. The operator must clean up the registry before the
        allocator can boot.
        """
        try:
            from project003.positions import get_open_positions
            opens = get_open_positions() or []

            # Group by owner so we can detect duplicates before mutating
            # state.
            from collections import defaultdict
            by_owner: "dict[str, list[dict]]" = defaultdict(list)
            for p in opens:
                owner = p.get("owner") or ""
                if not owner:
                    continue
                qty = int(p.get("qty", 0) or 0)
                avg = float(p.get("avg_price", 0.0) or 0.0)
                if qty <= 0 or avg <= 0:
                    continue
                by_owner[owner].append(p)

            duplicates = {o: rows for o, rows in by_owner.items()
                          if len(rows) > 1}
            if duplicates:
                # Page the operator and bail out. We do NOT pick one row
                # — the right answer is operator review.
                try:
                    from project003 import reliability as _rel
                    for owner, rows in duplicates.items():
                        _rel.alert(
                            "CRIT", "multi_open_registry_rows",
                            f"Allocator boot found {len(rows)} open "
                            f"registry rows for owner={owner}. The "
                            f"design assumes one open claim per owner; "
                            f"reconciliation must happen before the "
                            f"allocator can proceed.",
                            owner=owner,
                            osi_symbols=[r.get("osi_symbol") for r in rows],
                            qtys=[r.get("qty") for r in rows],
                        )
                except Exception:
                    log.exception("multi_open_registry_rows alert failed")
                log.error(
                    "Allocator: duplicate-owner rows detected during "
                    "reconstruction: %s — refusing to clobber claims",
                    {o: len(r) for o, r in duplicates.items()},
                )
                # Don't write any claims — caller will see _claims empty
                # and the system halt-on-error path takes over.
                return

            # F8 fix (2026-05-14 audit): acquire self._lock for the
            # claim-write phase. Without this, a concurrent submit_entry
            # could read partially-populated _claims, miss an
            # existing-owner claim that's about to be reconstructed,
            # and proceed to claim NEW capital → double-allocation.
            with self._lock:
                for owner, rows in by_owner.items():
                    p = rows[0]
                    osi = p.get("osi_symbol") or ""
                    qty = int(p.get("qty", 0) or 0)
                    avg = float(p.get("avg_price", 0.0) or 0.0)
                    dollars = qty * avg * 100.0
                    self._claims[owner] = ClaimRecord(
                        owner=owner, dollars=dollars, osi_symbol=osi,
                        trade_id=p.get("trade_id", ""), contracts=qty,
                        opened_at_epoch=time.time(),
                    )
            if opens:
                print(f"[ALLOCATOR] Reconstructed {len(by_owner)} claims "
                      f"from registry")
        except Exception:
            log.exception("claim reconstruction failed")

    # ── Read-only queries ─────────────────────────────────────────────

    def pool(self) -> float:
        """Settled cash, deployable today on this cash account.

        Synced from IBKR's `SettledCash` field — the only value safe to
        spend without risking a Good Faith Violation if today's position
        is closed intraday. Never includes unsettled proceeds.
        """
        self._maybe_sync_ibkr()
        return self._pool

    def unsettled(self) -> float:
        """Today's proceeds pending T+1 settlement (informational).

        NEVER deployable. Never used by `available_for()` or any entry
        path. Exists only so the UI can show 'cash arriving tomorrow'.
        Once IBKR settles those proceeds at T+1 open, the pool query
        absorbs them automatically (SettledCash grows); this counter
        does not — it is reset by `reset_intraday_accounting()` at the
        next session start.
        """
        return self._unsettled

    def reset_intraday_accounting(self) -> None:
        """Clear today's unsettled-proceeds counter at session start.

        Must be called once at the start of each trading session.
        IBKR's SettledCash already absorbed yesterday's settled
        proceeds overnight, so the local counter would double-count if
        not reset.
        """
        with self._lock:
            self._unsettled = 0.0

    def available_for(self, owner: str) -> float:
        """Capital this owner can deploy right now, AFTER subtracting
        other owners' claims + active reservations.

        Math is anchored to the FROZEN session_budget so each owner's
        slice doesn't shrink as the day progresses and cash is spent.
        Falls back to live SettledCash (`self._pool`) before
        start_session has been called (e.g., pre-9:30 ET or in tests).
        """
        self._maybe_sync_ibkr()
        with self._lock:
            self._expire_reservations_locked()
            budget = self._session_budget if self._session_budget > 0 else self._pool
            return self._available_against_budget_locked(owner, budget)

    def _available_against_budget_locked(self, owner: str,
                                           budget: float) -> float:
        """Caller holds the lock. Subtracts other owners' claims and
        reservations from `budget`."""
        other_claims = sum(
            c.dollars for o, c in self._claims.items() if o != owner
        )
        other_res = sum(
            r.dollars for o, r in self._reservations.items() if o != owner
        )
        return max(0.0, budget - other_claims - other_res)

    def status(self) -> dict:
        """Snapshot for /api/allocator/status."""
        with self._lock:
            self._expire_reservations_locked()
            return {
                "paper_mode": self._paper_mode,
                "pool": round(self._pool, 2),
                "session_budget": round(self._session_budget, 2),
                "session_date": self._session_date.isoformat() if self._session_date else None,
                "unsettled_today": round(self._unsettled, 2),
                "migration_alert": self._migration_alert_active,
                "migration_alert_threshold": self._migration_alert_threshold,
                "note": "cash account: sizing uses session_budget; `pool` is live SettledCash; `unsettled_today` is T+1 informational",
                "claims": {
                    o: {
                        "dollars": round(c.dollars, 2),
                        "osi": c.osi_symbol,
                        "contracts": c.contracts,
                        "trade_id": c.trade_id,
                    }
                    for o, c in self._claims.items()
                },
                "reservations": {
                    o: {
                        "dollars": round(r.dollars, 2),
                        "expires_at": dt.datetime.fromtimestamp(
                            r.expires_at_epoch, ET
                        ).isoformat(timespec="seconds"),
                    }
                    for o, r in self._reservations.items()
                },
            }

    # ── Owner registration ────────────────────────────────────────────

    def register_owner(self, owner: str, *, want_pct: float,
                       min_pct: float = 0.0,
                       contracts_cap: int = 2000,
                       expected_daily_entries: int = 1,
                       min_contracts_floor: int = 0,
                       force: bool = False) -> None:
        """Register a model's capital policy.

        Should be called once at startup, before the model fires any
        trades. `want_pct` is both the default sizing target and the
        hard ceiling. `min_contracts_floor` forces "at least N
        contracts" when the want_pct math otherwise produces 0 — set
        to 1 for models that should always trade something when a
        signal fires (e.g. m002 during the cash-account stage).

        F-AC-006: refuses to re-register an owner that currently has an
        open claim (otherwise the new profile would change the ceiling
        against an in-flight reservation). Pass `force=True` only when
        you've verified the claim state.
        """
        if not owner or want_pct <= 0 or want_pct > 1:
            raise ValueError(f"invalid owner registration: {owner} want_pct={want_pct}")
        if expected_daily_entries <= 0:
            raise ValueError(f"invalid expected_daily_entries: {expected_daily_entries}")
        if min_contracts_floor < 0:
            raise ValueError(f"invalid min_contracts_floor: {min_contracts_floor}")
        with self._lock:
            if owner in self._claims and not force:
                raise ValueError(
                    f"refusing to re-register {owner!r} while it has an "
                    f"open claim (trade_id={self._claims[owner].trade_id}); "
                    f"close the claim or pass force=True"
                )
            self._owners[owner] = OwnerProfile(
                owner=owner, want_pct=float(want_pct),
                min_pct=float(min_pct), contracts_cap=int(contracts_cap),
                expected_daily_entries=int(expected_daily_entries),
                min_contracts_floor=int(min_contracts_floor),
            )
            total = sum(
                p.want_pct * p.expected_daily_entries
                for p in self._owners.values()
            )
        floor_str = (f" floor={min_contracts_floor}ct"
                     if min_contracts_floor > 0 else "")
        print(f"[ALLOCATOR] Registered {owner}: want_pct={want_pct:.0%} "
              f"min_pct={min_pct:.0%} cap={contracts_cap}ct "
              f"entries/day={expected_daily_entries}{floor_str}")
        if total > 1.0:
            log.critical(
                "[ALLOCATOR] OVERSUBSCRIBED: sum(want_pct × entries/day) = %.0f%% "
                "of session_budget across owners %s. Trades may be refused "
                "mid-day when settled cash runs out.",
                total * 100, list(self._owners.keys()),
            )

    def start_session(self, today: Optional[dt.date] = None,
                       *, budget_override: Optional[float] = None,
                       force: bool = False) -> float:
        """Capture morning SettledCash as the session budget for the day.

        Must be called once per trading day, ideally right after 9:30 ET.
        Idempotent within the same date — second calls are no-ops unless
        `force=True`. Returns the session budget that was set.

        Side effects:
          - Re-syncs SettledCash from the broker (picks up overnight
            T+1 settlement). Same in both modes.
          - If budget crosses the $40k threshold, raises the migration
            alert flag (visible in /api/allocator/status).
        """
        today = today or dt.datetime.now(ET).date()
        with self._lock:
            if self._session_date == today and not force:
                return self._session_budget

            # Re-sync to pick up overnight settled balance, then clear
            # the intraday counter. IBKR (paper or live account) has
            # already absorbed yesterday's T+1 proceeds into SettledCash,
            # so the local _unsettled tally would double-count if kept.
            self._sync_settled_cash_from_ibkr_locked()
            self._unsettled = 0.0

            budget = (float(budget_override)
                      if budget_override is not None else self._pool)
            self._session_budget = budget
            self._session_date = today
            # F-AC-008: sweep stale reservations on session start. Without
            # this, yesterday's expired-but-never-read reservations linger
            # (the only sweep was inside `_expire_reservations_locked`
            # called from `available_for`/`reserve`/`status` — none of which
            # may fire if no one queries the allocator first thing).
            n_swept = 0
            if self._reservations:
                n_swept = len(self._reservations)
                self._reservations.clear()
            if n_swept:
                print(f"[ALLOCATOR] Session start swept {n_swept} stale "
                      f"reservation(s) from previous session")
            print(f"[ALLOCATOR] Session started {today.isoformat()}: "
                  f"budget=${budget:,.2f}")
            self._check_migration_threshold_locked()
            return budget

    def session_budget(self) -> float:
        """Frozen morning SettledCash for the active session. Returns
        0.0 if start_session hasn't been called yet (callers should
        treat that as 'session not yet open')."""
        return self._session_budget

    def _check_migration_threshold_locked(self) -> None:
        """Raise the migration-to-margin alert when settled cash crosses
        the $40k threshold. Caller holds the lock."""
        if self._session_budget >= self._migration_alert_threshold:
            if not self._migration_alert_active:
                self._migration_alert_active = True
                log.critical(
                    "[ALLOCATOR] MIGRATION ALERT — session_budget $%.0f crossed "
                    "$%.0f threshold. Cash-account ~3-trade-per-day ceiling no "
                    "longer makes sense. Migrate to a margin account "
                    "(Reg-T at >$25k, Portfolio Margin at >$110k) to unlock "
                    "T+0 buying power and unlimited intraday day-trades.",
                    self._session_budget, self._migration_alert_threshold,
                )
        else:
            self._migration_alert_active = False

    def _pick_pre_armed_option(self, direction: str) -> Optional[dict]:
        """Read the continuously pre-computed best option for `direction`
        from market_stream. Returns None if nothing is currently armed
        (no quotes, gateway down, etc).
        """
        try:
            from project003.data import market_stream
            state = market_stream.get_state()
            key = "best_long" if direction == "long" else "best_short"
            return state.get(key)
        except Exception:
            log.exception("pre-armed option lookup failed")
            return None

    # ── Reservations ──────────────────────────────────────────────────

    def reserve(self, owner: str, dollars: float,
                expires_at: dt.datetime) -> bool:
        """Pre-claim capital that auto-releases at `expires_at`. Returns
        True if reservation granted, False if insufficient capital."""
        if dollars <= 0 or not owner:
            return False
        with self._lock:
            available = self.available_for(owner)
            if available < dollars:
                log.info("[ALLOCATOR] %s reservation refused: want $%.2f have $%.2f",
                         owner, dollars, available)
                return False
            self._reservations[owner] = ReservationRecord(
                owner=owner, dollars=float(dollars),
                expires_at_epoch=expires_at.timestamp(),
            )
            print(f"[ALLOCATOR] {owner} reserved ${dollars:,.2f} until "
                  f"{expires_at.astimezone(ET).strftime('%H:%M:%S')} ET")
            return True

    def release_reservation(self, owner: str):
        """Drop reservation manually (e.g. window closed without firing)."""
        with self._lock:
            if owner in self._reservations:
                amt = self._reservations[owner].dollars
                del self._reservations[owner]
                print(f"[ALLOCATOR] {owner} released ${amt:,.2f} reservation")

    def _expire_reservations_locked(self):
        """Drop any reservations past their expiry. Caller holds lock."""
        now = time.time()
        stale = [o for o, r in self._reservations.items()
                 if r.expires_at_epoch < now]
        for o in stale:
            amt = self._reservations[o].dollars
            del self._reservations[o]
            print(f"[ALLOCATOR] {o} reservation expired (${amt:,.2f})")

    # ── Entry submission (broker proxy) ──────────────────────────────

    def submit_entry(self, *, owner: str, direction: str,
                     trade_id: str,
                     osi_symbol: Optional[str] = None,
                     bid: Optional[float] = None,
                     ask: Optional[float] = None,
                     want_pct: Optional[float] = None,
                     min_pct: Optional[float] = None,
                     contracts_cap: Optional[int] = None) -> EntryResult:
        """Atomically: pick the option (if not supplied), compute available
        capital, claim it, submit the order, reconcile fills.

        Two call modes:
          (a) Simple (recommended): owner + direction + trade_id only.
              Allocator reads `state["best_long"|"best_short"]` from
              market_stream (continuously pre-armed) and uses the
              registered owner profile for sizing.
          (b) Explicit: caller passes osi_symbol + bid + ask. Used by
              callers that pick their own option (e.g. model 002's
              internal allocator).

        Sizing rules:
          - If the owner is registered, want_pct/min_pct/contracts_cap
            default to the registered profile.
          - A caller-supplied `want_pct` is capped at the registered
            ceiling. A caller-supplied `min_pct` overrides directly.
          - Unregistered owners must pass explicit want_pct + min_pct.

        In PAPER mode: simulates fill at current mid (no broker call).
        In LIVE mode: routes through broker.services.execute_entry.
        """
        # ── Owner allow-list + claim-collision checks ──
        guard = self._validate_entry_request(owner=owner, trade_id=trade_id,
                                              osi_symbol=osi_symbol)
        if guard is not None:
            return guard

        # ── Resolve owner policy ──
        profile = self._owners.get(owner)
        policy = resolve_effective_policy(
            profile, want_pct=want_pct, min_pct=min_pct,
            contracts_cap=contracts_cap,
        )
        if policy is None:
            return EntryResult(
                success=False, error=f"owner_not_registered:{owner}",
            )

        # ── Resolve which option + validate the quote ──
        opt = self._resolve_entry_option(
            direction=direction, osi_symbol=osi_symbol, bid=bid, ask=ask,
        )
        if isinstance(opt, EntryResult):
            return opt
        osi_symbol, bid, ask, mid, premium_per_ct = opt

        # ── Sizing math + provisional claim (under lock) ──
        sized = self._resolve_entry_sizing(
            owner=owner, trade_id=trade_id, osi_symbol=osi_symbol,
            mid=mid, premium_per_ct=premium_per_ct, policy=policy,
        )
        if isinstance(sized, EntryResult):
            return sized
        (contracts, actual_dollars, budget, live_settled,
         available, approved_dollars) = sized

        # ── Outside lock: register with OMS, then submit to broker ──
        oms_handle = self._submit_entry_to_oms(
            owner=owner, direction=direction, trade_id=trade_id,
            osi_symbol=osi_symbol, contracts=contracts, ask=ask,
            live_settled=live_settled, available=available,
        )
        if isinstance(oms_handle, EntryResult):
            return oms_handle
        oms, oms_order = oms_handle

        # ── Submit to the broker + drive OMS from its fill report ──
        broker_out = self._submit_entry_to_broker(
            owner=owner, trade_id=trade_id, osi_symbol=osi_symbol,
            contracts=contracts, bid=bid, ask=ask,
            oms=oms, oms_order=oms_order,
            live_settled=live_settled, available=available,
        )
        if isinstance(broker_out, EntryResult):
            return broker_out
        fills = broker_out

        # ── Reconcile fills, verify against IBKR, finalize claim ──
        return self._reconcile_entry_fill(
            owner=owner, trade_id=trade_id, osi_symbol=osi_symbol,
            contracts=contracts, fills=fills,
            live_settled=live_settled, available=available,
            approved_dollars=approved_dollars,
        )

    def _validate_entry_request(self, *, owner: str, trade_id: str,
                                osi_symbol: Optional[str]
                                ) -> Optional[EntryResult]:
        """Owner allow-list + claim-collision guards. Returns an
        EntryResult to short-circuit on rejection, else None."""
        # ── Owner allow-list (symmetry with exit-path validate_owner) ──
        # Reject unknown owners BEFORE the broker call. Prior to 2026-05-13
        # the broker side called validate_owner but submit_entry did not,
        # so IBKR could fill an entry for an owner that the registry would
        # then reject — orphan position. See F-OWN-002.
        try:
            from project003.positions import validate_owner as _validate_owner
            _validate_owner(owner)
        except ValueError as ve:
            return EntryResult(
                success=False, error=f"unknown_owner:{owner}",
            )
        # F-CON-002 / F-GTW-007: idempotency on (owner, trade_id). Two
        # concurrent submits for the same owner would clobber the first
        # claim before its OMS record acks. Refuse the second.
        # F18 fix (2026-05-14 audit): also refuse if ANOTHER owner
        # already holds the exact same OSI. Two models on the same
        # strike will trip over each other's SELL orders and broker
        # stops at exit time (IBKR Error 202 on the second close).
        # The right call is to refuse the second entry — the picker
        # picks the same nearest-ATM strike for both, so this is a
        # configuration problem, not a market signal.
        with self._lock:
            existing_claim = self._claims.get(owner)
            if existing_claim is not None:
                if existing_claim.trade_id == trade_id:
                    return EntryResult(
                        success=False,
                        error=f"duplicate_submit:trade_id={trade_id}",
                    )
                return EntryResult(
                    success=False,
                    error=f"owner_has_open_claim:{existing_claim.trade_id}",
                )
            # F18: check for cross-owner OSI collision.
            if osi_symbol:
                for o, c in self._claims.items():
                    if o != owner and c.osi_symbol == osi_symbol:
                        return EntryResult(
                            success=False,
                            error=(
                                f"osi_held_by_other_owner:{o} "
                                f"already holds {osi_symbol}"
                            ),
                        )
        return None

    def _resolve_entry_option(self, *, direction: str,
                              osi_symbol: Optional[str],
                              bid: Optional[float], ask: Optional[float]):
        """Resolve the option to trade (pre-armed pick if not explicit)
        and validate the quote/premium. Returns a tuple
        (osi_symbol, bid, ask, mid, premium_per_ct) or an EntryResult
        on rejection."""
        # ── Resolve which option (if not explicit) ──
        if osi_symbol is None or bid is None or ask is None:
            picked = self._pick_pre_armed_option(direction)
            if picked is None:
                return EntryResult(
                    success=False, error="no_pre_armed_option",
                )
            osi_symbol = picked["osi_symbol"]
            bid = float(picked["bid"])
            ask = float(picked["ask"])

        mid = (bid + ask) / 2.0
        if bid <= 0 or ask <= 0 or mid <= 0:
            return EntryResult(success=False, error="invalid_quote")

        premium_per_ct = premium_per_contract(bid, ask)
        if premium_per_ct <= 0:
            return EntryResult(success=False, error="invalid_premium")
        return osi_symbol, bid, ask, mid, premium_per_ct

    def _resolve_entry_sizing(self, *, owner: str, trade_id: str,
                              osi_symbol: str, mid: float,
                              premium_per_ct: float, policy):
        """Sizing math + provisional claim, all under self._lock.
        Returns a tuple (contracts, actual_dollars, budget, live_settled,
        available, approved_dollars) or an EntryResult on rejection."""
        with self._lock:
            self._expire_reservations_locked()
            # Sizing is calculated against the FROZEN session_budget so
            # the dollar allocation is the same all day, regardless of
            # how much cash has been consumed by prior trades. Live
            # SettledCash (self._pool) is a separate hard refuse guard.
            budget = self._session_budget if self._session_budget > 0 else self._pool
            live_settled = self._pool
            available = self._available_against_budget_locked(owner, budget)

            want_dollars = compute_target_dollars(budget, policy.want_pct)
            approved_dollars = compute_approved_dollars(want_dollars, available)
            min_dollars = compute_target_dollars(budget, policy.min_pct)

            contracts = contracts_from_dollars(approved_dollars, premium_per_ct)

            # Min_pct check applies ONLY when no floor is set. With a
            # floor, the "at least N contracts" rule overrides the
            # fractional minimum.
            if policy.floor == 0 and approved_dollars < min_dollars:
                return EntryResult(
                    success=False, error="insufficient_capital",
                    pool_at_request=live_settled, available_at_request=available,
                )

            # F-AC-002: a caller-supplied contracts_cap below the
            # registered floor is a policy contradiction. Refuse instead
            # of silently clamping — the floor exists to prevent
            # under-sizing, so violating it without telling the caller
            # is wrong.
            if policy.floor > 0 and policy.contracts_cap < policy.floor:
                return EntryResult(
                    success=False, error="cap_below_floor",
                    pool_at_request=live_settled, available_at_request=available,
                )

            outcome = apply_contracts_floor(
                contracts, policy.floor,
                premium_per_contract=premium_per_ct,
                available=available, live_settled=live_settled,
            )
            if outcome.refuse_reason is not None:
                return EntryResult(
                    success=False, error=outcome.refuse_reason,
                    pool_at_request=live_settled, available_at_request=available,
                )
            contracts = apply_contracts_cap(outcome.contracts, policy.contracts_cap)
            if contracts <= 0:
                return EntryResult(
                    success=False, error="cant_afford_single_contract",
                    pool_at_request=live_settled, available_at_request=available,
                )

            actual_dollars = contracts * premium_per_ct

            # Final cash-account guard: cannot deploy more settled cash
            # than IBKR currently has. (Floor path also checks this, but
            # the want_pct path lands here for a clean refusal.)
            if actual_dollars > live_settled:
                return EntryResult(
                    success=False, error="insufficient_settled_cash",
                    pool_at_request=live_settled, available_at_request=available,
                )

            # Convert reservation → claim if one exists for this owner
            if owner in self._reservations:
                del self._reservations[owner]

            # Provisional claim (may adjust after fill reconciliation)
            self._claims[owner] = ClaimRecord(
                owner=owner, dollars=actual_dollars,
                osi_symbol=osi_symbol, trade_id=trade_id,
                contracts=contracts, opened_at_epoch=time.time(),
            )

            print(f"[ALLOCATOR] {owner} ENTRY claim: ${actual_dollars:,.2f} "
                  f"({contracts}ct × ${mid:.2f}) approved={approved_dollars/budget*100:.1f}% "
                  f"budget=${budget:,.2f} settled=${live_settled:,.2f} available=${available:,.2f}")
        return (contracts, actual_dollars, budget, live_settled,
                available, approved_dollars)

    def _submit_entry_to_oms(self, *, owner: str, direction: str,
                             trade_id: str, osi_symbol: str,
                             contracts: int, ask: float,
                             live_settled: float, available: float):
        """Create the OMS order record. Returns (oms, oms_order) or an
        EntryResult on OMS rejection (claim released)."""
        # ── Outside lock: register with OMS, then submit to broker ──
        # The OMS is the lifecycle authority. We create the order record
        # FIRST (state=NEW), then ask the broker. State transitions
        # (PENDING → WORKING → FILLED / REJECTED) are driven by what we
        # get back from the broker.
        from project003.oms import (
            OrderIntent, OrderSide, OrderState, OrderType, get_oms,
        )
        oms = get_oms()
        oms_order = oms.submit(
            owner=owner, intent=OrderIntent.ENTRY, trade_id=trade_id,
            osi_symbol=osi_symbol,
            side=OrderSide.BUY if direction == "long" else OrderSide.BUY,
            # Note: TSLA 0DTE strategy is always long the option
            # (calls for "long" stock view, puts for "short"). BUY on entry.
            order_type=OrderType.LMT,
            qty=contracts, limit_price=ask,
        )
        if oms_order.state == OrderState.REJECTED:
            # OMS rejected (duplicate, race, invalid). Release the claim.
            with self._lock:
                self._claims.pop(owner, None)
            return EntryResult(
                success=False, error=f"oms_{oms_order.error}",
                pool_at_request=live_settled, available_at_request=available,
            )
        return oms, oms_order

    def _submit_entry_to_broker(self, *, owner: str, trade_id: str,
                                osi_symbol: str, contracts: int,
                                bid: float, ask: float, oms, oms_order,
                                live_settled: float, available: float):
        """Submit the entry to the broker and drive the OMS from its fill
        report. Returns the broker `fills` list, or an EntryResult on a
        broker error (claim released)."""
        # ── Submit to the broker ──
        # One path, both modes. The mode only selects the gateway
        # (paper port 4002 / live 4001, chosen in broker.ib_client) and
        # the database (state_paths suffixes every file by mode). The
        # order, the OMS lifecycle, the broker round-trip, and the
        # registry write are identical — paper buys from IBKR's paper
        # account exactly the way live buys from the cash account.
        from project003.allocator.executor import execute_entry as _broker_entry
        oms.mark_submitted_to_broker(oms_order.order_id)
        fills, broker_err = _broker_entry(
            osi_symbol=osi_symbol, contracts=contracts,
            bid=bid, ask=ask, owner=owner, trade_id=trade_id,
        )
        if broker_err is not None:
            # Broker call raised — release claim, mark OMS rejected
            with self._lock:
                self._claims.pop(owner, None)
            oms.mark_rejected(oms_order.order_id, error=broker_err)
            return EntryResult(
                success=False, error=broker_err,
                pool_at_request=live_settled,
                available_at_request=available,
            )
        # Drive OMS from the broker's fill report. PENDING → FILLED is
        # allowed in the state machine for the synchronous-broker case.
        try:
            successful_fills = [f for f in fills
                                if getattr(f, "success", False)
                                and f.filled_qty > 0]
            if successful_fills:
                for f in successful_fills:
                    oms.record_fill(
                        oms_order.order_id,
                        fill_qty=int(f.filled_qty),
                        fill_price=float(f.filled_price),
                    )
            else:
                # No fills back from broker — order rejected
                oms.mark_rejected(oms_order.order_id, error="zero_fill")
        except Exception:
            log.exception("OMS fill processing raised — order state may be inconsistent")
        return fills

    def _reconcile_entry_fill(self, *, owner: str, trade_id: str,
                              osi_symbol: str, contracts: int, fills,
                              live_settled: float, available: float,
                              approved_dollars: float) -> EntryResult:
        """Reconcile broker fills, verify against IBKR, finalize the
        claim (partial-fill adjust), and build the EntryResult."""
        # ── Reconcile fills ──
        successful = [f for f in fills
                      if getattr(f, "success", False) and f.filled_qty > 0]
        actual_filled = sum(int(f.filled_qty or 0) for f in successful)

        if actual_filled <= 0:
            # Zero fill — release claim entirely
            with self._lock:
                self._claims.pop(owner, None)
            return EntryResult(
                success=False, error="zero_fill", fills=fills,
                pool_at_request=live_settled, available_at_request=available,
            )

        # H6 fix (2026-05-13 audit): symmetric to exit-side verify,
        # confirm IBKR actually holds the qty the broker reported.
        # Catches phantom-fill scenarios where success=True but the
        # account doesn't have the position. Runs in both modes — the
        # paper account is queried the same way the cash account is.
        try:
            from project003.services.reconcile import verify_entry_filled
            ev = verify_entry_filled(
                osi_symbol=osi_symbol, owner=owner,
                expected_qty=actual_filled,
            )
            if not ev.ok:
                with self._lock:
                    self._claims.pop(owner, None)
                try:
                    from project003 import reliability as _rel
                    _rel.alert(
                        "CRIT", "phantom_entry_fill",
                        f"verify_entry_filled refused commit for "
                        f"{osi_symbol}: {ev.reason}",
                        osi_symbol=osi_symbol, owner=owner,
                        ibkr_qty=ev.ibkr_qty,
                        expected=ev.expected_ibkr_qty,
                        other_owners=ev.other_owners_qty,
                    )
                except Exception:
                    pass
                return EntryResult(
                    success=False,
                    error=f"phantom_entry_fill: {ev.reason}",
                    fills=fills,
                    pool_at_request=live_settled,
                    available_at_request=available,
                )
        except Exception:
            log.exception("verify_entry_filled raised; skipping check")

        avg_price = sum(f.filled_price * f.filled_qty for f in successful) / actual_filled
        actual_cost = sum(f.filled_qty * f.filled_price * 100 for f in successful)

        with self._lock:
            # Partial fill — adjust claim down
            if actual_filled < contracts:
                self._claims[owner] = ClaimRecord(
                    owner=owner, dollars=actual_cost,
                    osi_symbol=osi_symbol, trade_id=trade_id,
                    contracts=actual_filled, opened_at_epoch=time.time(),
                )
            # Cash spent on entry leaves IBKR's SettledCash; the next
            # periodic _maybe_sync_ibkr picks it up. We don't touch
            # _pool here, in either mode, to avoid drift against the
            # broker's own number.
            claimed_now = self._claims[owner].dollars
            current_budget = self._session_budget if self._session_budget > 0 else self._pool

        return EntryResult(
            success=True, fills=fills,
            contracts_filled=actual_filled,
            avg_fill_price=avg_price,
            claimed_dollars=claimed_now,
            approved_pct=approved_dollars / current_budget if current_budget > 0 else 0,
            osi_symbol=osi_symbol,
            pool_at_request=live_settled, available_at_request=available,
        )

    # ── Exit submission ───────────────────────────────────────────────

    def submit_exit(self, *, owner: str, osi_symbol: str,
                    bid: float, ask: float, exit_reason: str = "",
                    entry_price: float = 0.0,
                    exit_pct: float = 100.0,
                    execution_style: str = "limit") -> ExitResult:
        """Atomically: submit exit order, release claim on success, update
        pool with realized P&L."""
        # ── Owner allow-list + bad-quote guard + claim capture ──
        guard = self._validate_exit_request(
            owner=owner, bid=bid, ask=ask, execution_style=execution_style,
        )
        if isinstance(guard, ExitResult):
            return guard
        claim = guard
        mid = (bid + ask) / 2.0

        # ── Register the exit with the OMS ──
        oms_handle = self._submit_exit_to_oms(
            owner=owner, osi_symbol=osi_symbol, bid=bid,
            exit_pct=exit_pct, claim=claim,
        )
        if isinstance(oms_handle, ExitResult):
            return oms_handle
        oms, oms_order = oms_handle

        # ── Submit to the broker + drive OMS from its fill report ──
        broker_out = self._submit_exit_to_broker(
            owner=owner, osi_symbol=osi_symbol, bid=bid, ask=ask,
            exit_pct=exit_pct, execution_style=execution_style,
            exit_reason=exit_reason, claim=claim,
            oms=oms, oms_order=oms_order,
        )
        if isinstance(broker_out, ExitResult):
            return broker_out
        fills, successful, actual_filled = broker_out

        # ── Verify the close against IBKR truth ──
        verify_err = self._verify_exit_against_ibkr(
            owner=owner, osi_symbol=osi_symbol, claim=claim,
            actual_filled=actual_filled, fills=fills,
        )
        if verify_err is not None:
            return verify_err

        avg_price = sum(f.filled_price * f.filled_qty for f in successful) / actual_filled

        # Compute realized P&L
        if entry_price > 0:
            realized_pnl = (avg_price - entry_price) * actual_filled * 100.0
        else:
            # Use the claim's per-contract cost as entry estimate
            implied_entry = claim.dollars / claim.contracts / 100.0 if claim.contracts > 0 else 0
            realized_pnl = (avg_price - implied_entry) * actual_filled * 100.0

        # ── BF2 re-validate + release/adjust the claim under lock ──
        return self._finalize_exit_claim(
            owner=owner, osi_symbol=osi_symbol, claim=claim,
            actual_filled=actual_filled, avg_price=avg_price,
            realized_pnl=realized_pnl, fills=fills,
        )

    def _validate_exit_request(self, *, owner: str, bid: float, ask: float,
                               execution_style: str):
        """Owner allow-list, bad-quote guard, and claim capture for an
        exit. Returns the live `ClaimRecord` to operate on, or an
        ExitResult to short-circuit on rejection."""
        # Owner allow-list — symmetric with submit_entry. See F-OWN-002.
        try:
            from project003.positions import validate_owner as _validate_owner
            _validate_owner(owner)
        except ValueError:
            return ExitResult(success=False, error=f"unknown_owner:{owner}")
        # H4 fix (2026-05-13 audit): refuse exits with bad quotes. Entry
        # path has this guard, exit didn't. Stale L1 + EOD watchdog
        # could otherwise post a LMT SELL @ $0 that IBKR rejects (or
        # worse — fills at $0.01). Caller can recompute with market
        # execution if the symbol's quotes have failed entirely.
        if execution_style != "market" and (bid <= 0 or ask <= 0):
            return ExitResult(
                success=False,
                error=(
                    f"bad_quote_for_limit_exit: bid={bid} ask={ask} — "
                    f"caller should retry with execution_style='market'"
                ),
            )
        # BF2 (2026-05-14 pass-3): the original F10 captured snapshot
        # variables that were then NEVER USED — every line below still
        # read the live `claim` object, so the race was wide open.
        # ClaimRecord objects are replaced wholesale (never mutated in
        # place — see `self._claims[owner] = ClaimRecord(...)` and
        # `del self._claims[owner]`), so the `claim` reference itself
        # is a valid identity token. We capture it here, then RE-VALIDATE
        # IDENTITY under the lock right before the final mutation
        # (search "BF2 re-validate" below). If a concurrent
        # reconcile_close_after_broker_failure or a second submit_exit
        # replaced/deleted the claim during the broker round-trip, we
        # refuse to mutate stale state and let the caller's verify loop
        # (the authoritative path) resolve it.
        with self._lock:
            if owner not in self._claims:
                return ExitResult(success=False, error="no_open_claim")
            claim = self._claims[owner]
        return claim

    def _submit_exit_to_oms(self, *, owner: str, osi_symbol: str,
                            bid: float, exit_pct: float, claim):
        """Register the exit with the OMS. Returns (oms, oms_order) or an
        ExitResult on rejection."""
        # Register the exit with the OMS BEFORE submitting to the broker.
        # The OMS enforces "one active exit per trade_id" — if a cascade
        # exit and force-close race for the same position, the second
        # caller is refused here, not by IBKR after both orders are live.
        from project003.oms import (
            OrderIntent, OrderSide, OrderState, OrderType, get_oms,
        )
        oms = get_oms()
        is_partial_cut = exit_pct < 100.0
        qty_to_exit = int(claim.contracts * exit_pct / 100.0)
        if qty_to_exit <= 0:
            # Refuse silent full-close: a partial cut request that rounds
            # to zero contracts must NOT be promoted to closing everything.
            # Caller has to know the cut was too small (e.g. model001's
            # 70/30 path on a 1-ct claim) so it can advance state correctly
            # rather than discover later that the "runner" was already sold.
            # Full closes (exit_pct >= 100) fall through to claim.contracts.
            if is_partial_cut:
                return ExitResult(
                    success=False,
                    error=(
                        f"qty_rounds_to_zero: {exit_pct:.1f}% of "
                        f"{claim.contracts}ct rounds to 0; caller must "
                        f"use exit_pct=100 to close a small position"
                    ),
                )
            qty_to_exit = claim.contracts
        oms_order = oms.submit(
            owner=owner,
            intent=OrderIntent.PARTIAL_CUT if is_partial_cut else OrderIntent.EXIT,
            trade_id=claim.trade_id,
            osi_symbol=osi_symbol,
            side=OrderSide.SELL,
            order_type=OrderType.LMT,
            qty=qty_to_exit,
            limit_price=bid,
        )
        if oms_order.state == OrderState.REJECTED:
            return ExitResult(success=False, error=f"oms_{oms_order.error}")
        return oms, oms_order

    def _submit_exit_to_broker(self, *, owner: str, osi_symbol: str,
                               bid: float, ask: float, exit_pct: float,
                               execution_style: str, exit_reason: str,
                               claim, oms, oms_order):
        """Submit the exit to the broker and drive the OMS from its fill
        report. Returns (fills, successful, actual_filled) or an
        ExitResult on broker error / zero fill."""
        # ── Submit to the broker ──
        # One path, both modes (see submit_entry). The mode only picks
        # the gateway + database; the SELL goes to IBKR identically.
        from project003.allocator.executor import execute_exit as _broker_exit
        oms.mark_submitted_to_broker(oms_order.order_id)
        fills, broker_err = _broker_exit(
            osi_symbol=osi_symbol, contracts=claim.contracts,
            bid=bid, ask=ask, exit_pct=exit_pct,
            execution_style=execution_style,
            exit_reason=exit_reason, owner=owner,
        )
        if broker_err is not None:
            oms.mark_rejected(oms_order.order_id, error=broker_err)
            # The broker call failed — but we don't know if IBKR filled
            # before the error (timeout / disconnect mid-flight). For a
            # FULL exit, query IBKR truth: if the position is gone, the
            # SELL DID fill despite the error and we MUST release the
            # claim (otherwise it blocks re-entry forever — the orphan-
            # incident class). For PARTIAL cuts the recovery is more
            # delicate (we don't know which contracts filled), so we
            # keep the claim + alert and let the reconciler resolve it.
            is_full_exit = exit_pct >= 100.0
            if is_full_exit:
                try:
                    from project003.services.reconcile import verify_exit_closed
                    rec = verify_exit_closed(
                        osi_symbol=osi_symbol, owner=owner,
                        claim_contracts_before=claim.contracts,
                        reported_filled=claim.contracts,
                    )
                except Exception:
                    log.exception("verify_exit_closed raised on broker-err recovery path")
                    rec = None
                if rec is not None and rec.ok:
                    # IBKR confirms the position is gone — release the
                    # claim via the proper bookkeeping path. Exit price
                    # is ESTIMATED from mid because no real fill report
                    # came back; the IBKR statement will have the truth.
                    mid_est = (bid + ask) / 2.0 if (bid > 0 and ask > 0) else 0.0
                    self.reconcile_close_after_broker_failure(
                        owner=owner, contracts_closed=int(claim.contracts),
                        avg_exit_price=float(mid_est),
                    )
                    try:
                        from project003 import reliability as _rel
                        _rel.alert(
                            "HIGH", "exit_broker_err_but_filled",
                            f"submit_exit broker call raised ({broker_err}) for "
                            f"{owner} {osi_symbol}, but verify_exit_closed shows "
                            f"the position is gone — SELL actually filled. Claim "
                            f"released via reconcile_close_after_broker_failure. "
                            f"Exit price ESTIMATED from mid (${mid_est:.4f}); the "
                            f"real fill price is in the IBKR statement.",
                            owner=owner, osi_symbol=osi_symbol,
                            broker_err=broker_err, est_exit_price=mid_est,
                        )
                    except Exception:
                        pass
                    return ExitResult(
                        success=False,
                        error=f"broker_err_reconciled_via_ibkr:{broker_err}",
                    )
            # Either partial cut, or IBKR truth says position is still
            # ours — keep the claim, alert, return error so caller retries.
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "HIGH", "exit_broker_err_claim_retained",
                    f"submit_exit broker call raised ({broker_err}) for "
                    f"{owner} {osi_symbol} (exit_pct={exit_pct:.1f}). "
                    f"Claim retained; caller should retry on next tick. "
                    f"Reconciler watchdog will catch divergence if IBKR "
                    f"actually did fill.",
                    owner=owner, osi_symbol=osi_symbol, broker_err=broker_err,
                    exit_pct=exit_pct,
                )
            except Exception:
                pass
            return ExitResult(success=False, error=broker_err)
        # Drive OMS from the broker's fill report.
        try:
            successful_fills = [f for f in fills
                                if getattr(f, "success", False)
                                and f.filled_qty > 0]
            if successful_fills:
                for f in successful_fills:
                    oms.record_fill(
                        oms_order.order_id,
                        fill_qty=int(f.filled_qty),
                        fill_price=float(f.filled_price),
                    )
            else:
                oms.mark_rejected(oms_order.order_id, error="zero_fill")
        except Exception:
            log.exception("OMS exit-fill processing raised")

        successful = [f for f in fills
                      if getattr(f, "success", False) and f.filled_qty > 0]
        actual_filled = sum(int(f.filled_qty or 0) for f in successful)

        if actual_filled <= 0:
            # Zero fill — keep claim active so the caller can retry
            return ExitResult(success=False, error="zero_fill", fills=fills)
        return fills, successful, actual_filled

    def _verify_exit_against_ibkr(self, *, owner: str, osi_symbol: str,
                                  claim, actual_filled: int, fills
                                  ) -> Optional[ExitResult]:
        """Reconcile the reported exit fill against IBKR's position list.
        Returns an ExitResult on mismatch (claim retained), else None."""
        # Cross-state reconciliation lives in services.reconcile so the
        # invariant ("trust the broker's word only after verifying its
        # position list") is one function, callable from anywhere. Runs
        # in both modes — the paper account is queried like the cash one.
        from project003.services.reconcile import verify_exit_closed
        rec = verify_exit_closed(
            osi_symbol=osi_symbol,
            owner=owner,
            claim_contracts_before=claim.contracts,
            reported_filled=actual_filled,
        )
        if not rec.ok:
            log.error("RECONCILE MISMATCH after exit %s: %s — claim NOT released",
                      osi_symbol, rec.reason)
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "CRIT", "reconcile_mismatch",
                    f"exit reconcile failed for {osi_symbol}: "
                    f"{rec.reason}. Claim retained; caller should retry "
                    f"for {rec.remaining_ours} contracts.",
                    osi_symbol=osi_symbol, owner=owner,
                    ibkr_qty=rec.ibkr_qty,
                    other_owners_qty=rec.other_owners_qty,
                    remaining_ours=rec.remaining_ours,
                    reported_filled=actual_filled,
                )
            except Exception:
                pass
            return ExitResult(
                success=False,
                error=f"exit_did_not_fill:remaining={rec.remaining_ours}",
                fills=fills,
            )
        return None

    def _finalize_exit_claim(self, *, owner: str, osi_symbol: str, claim,
                             actual_filled: int, avg_price: float,
                             realized_pnl: float, fills) -> ExitResult:
        """BF2 re-validate + release/adjust the claim under self._lock,
        credit unsettled proceeds, and build the ExitResult."""
        with self._lock:
            # BF2 re-validate: confirm the claim is STILL the exact
            # object we captured before the broker round-trip. If a
            # concurrent reconcile / second submit_exit replaced or
            # deleted it, our `claim.contracts` / `claim.dollars` are
            # stale — mutating now would double-credit or KeyError.
            # The broker SELL already executed, so this is a genuine
            # conflict: alert CRIT and let the caller's verify loop
            # reconcile against IBKR truth.
            if self._claims.get(owner) is not claim:
                log.error(
                    "BF2: claim for %s changed during exit round-trip "
                    "(concurrent reconcile/submit_exit) — refusing to "
                    "mutate stale claim state", owner,
                )
                try:
                    from project003 import reliability as _rel
                    _rel.alert(
                        "CRIT", "exit_claim_changed_mid_flight",
                        f"submit_exit for {owner} {osi_symbol}: the claim "
                        f"was replaced/deleted by another thread during "
                        f"the broker round-trip. Broker SELL of "
                        f"{actual_filled}ct DID execute; caller's verify "
                        f"loop must reconcile.",
                        owner=owner, osi_symbol=osi_symbol,
                        actual_filled=actual_filled,
                    )
                except Exception:
                    pass
                return ExitResult(
                    success=False,
                    error="claim_changed_mid_flight",
                    fills=fills,
                    contracts_filled=actual_filled,
                )
            if actual_filled >= claim.contracts:
                # Full exit — release claim, route proceeds.
                # Cash-account T+1 mechanics: proceeds park in unsettled
                # until next morning's start_session re-syncs SettledCash
                # from IBKR. Identical in both modes — IBKR's paper
                # account simulates the same T+1 settlement the cash
                # account enforces.
                del self._claims[owner]
                proceeds = claim.dollars + realized_pnl
                self._unsettled += proceeds
                print(f"[ALLOCATOR] {owner} EXIT released ${claim.dollars:,.2f} "
                      f"P&L=${realized_pnl:+,.2f} settled=${self._pool:,.2f} "
                      f"unsettled=${self._unsettled:,.2f}")
            else:
                # Partial exit — adjust claim down. Proceeds from the
                # filled portion (cost + P&L) park in unsettled (T+1).
                remaining_contracts = claim.contracts - actual_filled
                per_ct_cost = claim.dollars / claim.contracts
                cut_dollars = actual_filled * per_ct_cost
                self._claims[owner] = ClaimRecord(
                    owner=owner,
                    dollars=remaining_contracts * per_ct_cost,
                    osi_symbol=claim.osi_symbol,
                    trade_id=claim.trade_id,
                    contracts=remaining_contracts,
                    opened_at_epoch=claim.opened_at_epoch,
                )
                proceeds = cut_dollars + realized_pnl
                self._unsettled += proceeds
                print(f"[ALLOCATOR] {owner} PARTIAL EXIT: filled {actual_filled}/"
                      f"{claim.contracts} P&L=${realized_pnl:+,.2f} "
                      f"settled=${self._pool:,.2f} unsettled=${self._unsettled:,.2f}")

        # The broker path (execute_exit → _register_exit_fills) already
        # decremented the position registry from the IBKR fill report —
        # in both modes. Nothing to mirror here.
        return ExitResult(
            success=True, fills=fills,
            contracts_filled=actual_filled,
            avg_fill_price=avg_price,
            realized_pnl_dollars=realized_pnl,
        )

    # ── Manual claim adjustment (rare) ────────────────────────────────

    def abandon_claim(self, owner: str):
        """Drop a claim without exit (use only on irrecoverable errors)."""
        with self._lock:
            if owner in self._claims:
                amt = self._claims[owner].dollars
                del self._claims[owner]
                log.warning("[ALLOCATOR] %s claim ABANDONED (${%.2f})", owner, amt)

    def reconcile_close_after_broker_failure(
        self, *, owner: str, contracts_closed: int,
        avg_exit_price: float,
    ) -> bool:
        """Catch up allocator books when risk_management's three-signal
        verify confirms a close that submit_exit reported as failed (e.g.
        broker call timeout while IBKR actually filled the order).

        Mirrors submit_exit's success-path bookkeeping: decrement claim,
        credit unsettled, close the paper registry row. Without this,
        the owner's claim would stick forever and block future entries
        with `owner_has_open_claim`.

        Returns True if a claim was reconciled, False if nothing to do.
        """
        with self._lock:
            if owner not in self._claims:
                return False
            claim = self._claims[owner]
            n = min(max(int(contracts_closed), 0), int(claim.contracts))
            if n <= 0:
                return False
            implied_entry = (claim.dollars / claim.contracts / 100.0
                             if claim.contracts > 0 else 0.0)
            realized_pnl = (float(avg_exit_price) - implied_entry) * n * 100.0
            per_ct_cost = claim.dollars / claim.contracts
            cut_dollars = n * per_ct_cost

            if n >= claim.contracts:
                del self._claims[owner]
                proceeds = claim.dollars + realized_pnl
                self._unsettled += proceeds
            else:
                remaining = claim.contracts - n
                self._claims[owner] = ClaimRecord(
                    owner=owner,
                    dollars=remaining * per_ct_cost,
                    osi_symbol=claim.osi_symbol,
                    trade_id=claim.trade_id,
                    contracts=remaining,
                    opened_at_epoch=claim.opened_at_epoch,
                )
                proceeds = cut_dollars + realized_pnl
                self._unsettled += proceeds

            log.warning(
                "[ALLOCATOR] %s reconciled CLOSE after broker failure: "
                "%dct @ $%.4f P&L=$%+.2f (pool=$%.2f unsettled=$%.2f)",
                owner, n, avg_exit_price, realized_pnl,
                self._pool, self._unsettled,
            )
            osi = claim.osi_symbol
            claim_ct = int(claim.contracts)

        # The broker call failed, so _register_exit_fills never ran —
        # decrement the registry here. Same in both modes (the registry
        # DB itself is mode-separated by state_paths).
        try:
            from project003.positions import (
                record_close, record_partial_close,
            )
            if int(n) >= claim_ct:
                record_close(
                    broker="ibkr", osi_symbol=osi,
                    exit_price=float(avg_exit_price),
                )
            else:
                record_partial_close(
                    broker="ibkr", osi_symbol=osi,
                    qty_closed=int(n), exit_price=float(avg_exit_price),
                )
        except Exception:
            log.exception(
                "close-registry failed during reconcile_after_failure"
            )
        return True


# ── Singleton ─────────────────────────────────────────────────────────

_allocator_instance: Optional[CapitalAllocator] = None
# H8 fix (2026-05-13 audit): double-checked locking around init so two
# threads racing the first call can't each construct an instance and
# leave the loser holding a phantom reference. App boot fires
# model001 + model002 schedulers in parallel; both reach
# `get_capital_allocator()` at startup.
_allocator_init_lock = threading.Lock()


def get_capital_allocator() -> CapitalAllocator:
    global _allocator_instance
    if _allocator_instance is None:
        with _allocator_init_lock:
            if _allocator_instance is None:
                _allocator_instance = CapitalAllocator()
    return _allocator_instance
