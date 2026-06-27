"""Model 002 v2 — XGB-driven TSLA 0DTE strategy.

A `StrategyModel` (see `project003/models/base.py`): the base owns the
order pipeline, the position state machine, restart recovery, the
stuck-exit retry, the EOD watchdog and the daily cap. This module is
strategy ONLY:

    Signal: XGB classifier scoring every L2 book update. Two models
            (long, short), 60-min horizon, threshold 0.55. Score ≥
            threshold AND state CLOSED → `submit_entry`.
    Exit:   cascade_30_80 — target1 (+10%) arms a 5pp trail from MFE,
            target2 (+80%) closes, stop (−15%) closes, time_out at
            120 min. The cascade emits an exit-trigger dict; the base's
            `submit_exit` does the broker round-trip.
    Sizing: 15% of session_budget (3% under verification), cap 2000.

Strategy locked 2026-05-12 by 4-fold walk-forward (3,163 OOS trades,
WR 85.8%, Sharpe 4.69 — see RESULTS_LONG.md). The cascade thresholds
were retuned 2026-05-12 evening for realistic TSLA 0DTE premiums (see
`constants.py`).
"""
from __future__ import annotations

import datetime as dt
import logging
import time
import traceback
from collections import deque
from typing import Optional
from zoneinfo import ZoneInfo

import numpy as np

from project003.models.base import ModelState, StrategyModel
from project003.models.series_00.model002.cascade_exit import Model002CascadeExit
from project003.models.series_00.model002.constants import (
    CASCADE_STOP_PCT,
    CASCADE_TARGET1_PCT,
    CASCADE_TARGET2_PCT,
    CONTRACTS_HARD_CAP,
    ENTRY_CUTOFF_0DTE_MIN,
    ENTRY_CUTOFF_1DTE_MIN,
    ENTRY_HORIZON_MIN,
    ENTRY_THRESHOLD,
    FORCE_EXIT_0DTE_MIN,
    FORCE_EXIT_1DTE_MIN,
    FORCE_EXIT_MIN_FROM_OPEN,
    LUNCH_BLOCK_END_MIN,
    LUNCH_BLOCK_START_MIN,
    MIN_TRIGGER_SPACING_S,
    NO_NEW_ENTRIES_AFTER_MIN,
    POSITION_SIZE_FRAC,
    PRICE_HISTORY_MAX_AGE_S,
    RETURN_LOOKBACKS_S,
    SESSION_OPEN_MIN_FROM_OPEN,
)
from project003.models.series_00.model002.xgb_scorer import _XGBLiveScorer

log = logging.getLogger("model002.scheduler")
ET = ZoneInfo("America/New_York")


class _Signal:
    """Lightweight entry-signal carrier passed through `submit_entry`."""

    __slots__ = ("direction", "score")

    def __init__(self, direction: str, score: float):
        self.direction = direction
        self.score = float(score)


class Model002Scheduler(StrategyModel):
    """Model 002 — XGB entry + cascade_30_80 exit, on the shared pipeline."""

    # ── StrategyModel config ─────────────────────────────────────────
    owner = "model002"
    owner_short = "m2"
    want_pct = POSITION_SIZE_FRAC * 0.5   # 15% of session_budget
    min_pct = 0.05
    contracts_cap = CONTRACTS_HARD_CAP
    max_daily_entries = 0                 # 0 = unlimited. The 60s
    #                                       MIN_TRIGGER_SPACING_S is the
    #                                       real rate limiter; the old
    #                                       15-cap (M5 audit) just
    #                                       arbitrarily capped good days.
    verification_want_pct = 0.03
    verification_cap = 1

    def __init__(self):
        # Strategy state must exist before super().__init__ runs — the
        # scorer/extractor are created here for clarity.
        self._scorer = _XGBLiveScorer(horizon_min=ENTRY_HORIZON_MIN)
        self._feature_extractor = None
        self._price_hist: deque[tuple[float, float]] = deque()
        self._last_trigger_epoch: float = 0.0
        self._cascade: Optional[Model002CascadeExit] = None
        self._recorder = None
        self._last_entry_phases: dict = {}
        # Operator/test-harness override for the EOD force-exit minute.
        # None → use the DTE-aware value (see force_exit_min property).
        self._force_exit_override: Optional[float] = None
        super().__init__()

    # ── DTE-aware end-of-session windows ──────────────────────────────
    def _current_dte(self) -> int:
        """Days-to-expiration of the option chain m002 would trade.
        0 = expires today (0DTE). Fails safe to 0 (the conservative,
        earlier-cutoff case) if the expiration can't be read."""
        try:
            from project003.data import market_stream
            exp = getattr(market_stream, "_expiration", None)
            if exp is None:
                return 0
            if isinstance(exp, str):
                import datetime as _dt
                exp = _dt.date.fromisoformat(exp)
            today = dt.datetime.now(ET).date()
            return max(0, (exp - today).days)
        except Exception:
            return 0

    @property
    def force_exit_min(self) -> float:
        """EOD force-close minute, DTE-aware. 0DTE flattens at 15:45
        (before the 16:00 expiration); 1DTE+ runs to 15:59. An operator
        or the test harness can pin a fixed value via the setter."""
        if self._force_exit_override is not None:
            return self._force_exit_override
        return (FORCE_EXIT_0DTE_MIN if self._current_dte() == 0
                else FORCE_EXIT_1DTE_MIN)

    @force_exit_min.setter
    def force_exit_min(self, value: float) -> None:
        self._force_exit_override = float(value)

    # ─────────────────────────────────────────────────────────────────
    # Boot hooks
    # ─────────────────────────────────────────────────────────────────

    def _load_weights(self) -> bool:
        if not self._scorer.load():
            print("[MODEL002] scheduler: scorer load FAILED")
            return False
        try:
            from project003.shared.book_features import BookFeatureExtractor
            self._feature_extractor = BookFeatureExtractor()
        except Exception:
            traceback.print_exc()
            print("[MODEL002] scheduler: feature extractor init FAILED")
            return False
        return True

    def _register_owner(self) -> None:
        # model002 owns the allocator's mode initialization (model001
        # rides whatever mode the gateway is in).
        from project003.allocator import get_capital_allocator
        allocator = get_capital_allocator()
        allocator.initialize(paper_mode=self._paper_mode)
        want_pct, cap = self._sizing_overrides()
        allocator.register_owner(
            "model002",
            want_pct=want_pct,
            min_pct=0.0,
            expected_daily_entries=4,
            contracts_cap=cap,
            min_contracts_floor=1,
            force=True,
        )

    def _on_started(self) -> None:
        self._session_started = True
        try:
            from project003.allocator import get_capital_allocator
            pool = get_capital_allocator().pool()
        except Exception:
            pool = 0.0
        print(
            f"[MODEL002] scheduler STARTED "
            f"(paper_mode={self._paper_mode}, "
            f"threshold={ENTRY_THRESHOLD:.2f}, "
            f"horizon={ENTRY_HORIZON_MIN}min, exit=cascade_30_80, "
            f"pool=${pool:,.2f})"
        )

    def _stop_main_loop(self) -> None:
        with self._lock:
            self._price_hist.clear()

    # ─────────────────────────────────────────────────────────────────
    # Strategy — entry
    # ─────────────────────────────────────────────────────────────────

    def _strategy_on_stock_tick(self, price: float, bid: float, ask: float,
                                ts_epoch: float) -> None:
        """Maintain the rolling price history that feeds the XGB return
        features. (Session anchoring + EOD force-close are owned by the
        base.)"""
        if price <= 0:
            return
        with self._lock:
            self._price_hist.append((ts_epoch, float(price)))
            cutoff = ts_epoch - PRICE_HISTORY_MAX_AGE_S
            while self._price_hist and self._price_hist[0][0] < cutoff:
                self._price_hist.popleft()

    def _strategy_on_trade(self, size: int, signed: int,
                           ts_epoch: float) -> None:
        """Feed a trade print into the book-feature extractor's trade
        history. Drives the trade-flow features (large_trade_ratio,
        trade_arrival_rate, trade_size_trend, trade_intensity) and the
        adaptive wall-size threshold. Appends to the exact channels
        build_book_dataset.py feeds, so live features match trained ones."""
        if self._feature_extractor is None or size <= 0:
            return
        aggressor = "B" if signed > 0 else "A"
        ext = self._feature_extractor
        ext._trade_history.append((float(ts_epoch), int(size), aggressor))
        ext._volume_window.append((float(ts_epoch), int(size)))

    def _strategy_on_book_update(self, bid_levels, ask_levels,
                                 ts_epoch: float) -> None:
        """Update the L2 feature extractor every tick; when idle and in
        the allowed window, score the XGB classifier and fire an entry."""
        if self._feature_extractor is None:
            return
        if not bid_levels or not ask_levels:
            return
        try:
            from project003.shared.book_features import RichBookSnapshot
            best_bid = float(bid_levels[0][0])
            best_ask = float(ask_levels[0][0])
            mid = (best_bid + best_ask) / 2.0
            # RichBookSnapshot + update_rich so the trade-flow features
            # get computed (plain update() skips them). Order-count and
            # event fields are left empty — IBKR's API can't supply them,
            # so those features are excluded from the model. Trade
            # history is fed separately via _strategy_on_trade.
            snap = RichBookSnapshot(
                bids=[(float(p), int(s)) for p, s in bid_levels],
                asks=[(float(p), int(s)) for p, s in ask_levels],
                mid=mid, spread=best_ask - best_bid,
                timestamp=float(ts_epoch),
            )
            self._feature_extractor.update_rich(snap)
        except Exception:
            log.exception("model002 feature update failed")
            return

        # Only score when idle and inside the entry window.
        with self._lock:
            if self._state is not ModelState.CLOSED:
                return
            if not self._in_allowed_window(ts_epoch):
                return
            if ts_epoch - self._last_trigger_epoch < MIN_TRIGGER_SPACING_S:
                return
            if (not self._price_hist
                    or self._price_hist[-1][0] - self._price_hist[0][0] < 30):
                return  # warmup — need ~30s of price history
            feats = self._build_feature_vector_locked(ts_epoch)
            if feats is None:
                return

        # Score outside the lock — predict() can take ms.
        p_long, p_short = self._scorer.score(feats)
        if max(p_long, p_short) < ENTRY_THRESHOLD:
            return
        direction = "long" if p_long >= p_short else "short"
        score = max(p_long, p_short)
        print(
            f"[MODEL002] ENTRY signal: {direction.upper()} "
            f"p_long={p_long:.3f} p_short={p_short:.3f} "
            f"(threshold={ENTRY_THRESHOLD:.2f})"
        )
        with self._lock:
            self._last_trigger_epoch = ts_epoch
        self._last_entry_phases = {
            "t0_signal_received_ns": time.perf_counter_ns(),
        }
        # Shadow tracker — fire-and-forget. Captures EVERY signal the
        # model wanted to fire (including ones the real allocator will
        # refuse for insufficient_settled_cash). Used to measure true
        # OOS WR/PnL without the T+1 throttle. See services/m002_shadow.py.
        try:
            from project003.services.m002_shadow import log_signal
            log_signal(direction, score=float(score))
        except Exception:
            pass
        self.submit_entry(direction, signal=_Signal(direction, score))

    def _in_allowed_window(self, ts_epoch: float) -> bool:
        """Entries are gated to the session window. The late cutoff is
        DTE-aware: 0DTE stops at 15:25 (must be flat before the 16:00
        expiration); 1DTE+ runs to 15:55 (no same-day expiration risk).
        The 11:30-12:30 lunch lull is carved out — the continuation edge
        decays there (63% WR vs 87% rest-of-day)."""
        mins = self._mins_since_open(ts_epoch)
        if LUNCH_BLOCK_START_MIN <= mins < LUNCH_BLOCK_END_MIN:
            return False
        cutoff = (ENTRY_CUTOFF_0DTE_MIN if self._current_dte() == 0
                  else ENTRY_CUTOFF_1DTE_MIN)
        return SESSION_OPEN_MIN_FROM_OPEN <= mins <= cutoff

    def _build_feature_vector_locked(self, ts_epoch: float
                                     ) -> Optional[np.ndarray]:
        """52-feature vector: 48 book features + 4 trailing returns
        (10s/30s/60s/300s) from the price history. Caller holds `_lock`."""
        try:
            book_feats = self._feature_extractor.feature_vector()
        except Exception:
            log.exception("model002 feature_vector() raised")
            return None
        if book_feats is None or len(book_feats) != 48:
            return None
        cur = self._price_hist[-1][1]
        rets = np.zeros(4, dtype=np.float32)
        for i, lookback in enumerate(RETURN_LOOKBACKS_S):
            target_ts = ts_epoch - lookback
            ref = None
            for (t, p) in self._price_hist:
                if t <= target_ts:
                    ref = p
                else:
                    break
            if ref is None or ref <= 0:
                rets[i] = 0.0
            else:
                rets[i] = (cur - ref) / ref * 100.0
        return np.concatenate([
            np.asarray(book_feats, dtype=np.float32), rets,
        ])

    def _resolve_option(self, direction, override_osi, override_bid,
                        override_ask):
        # Phase 1 latency marker — option being picked.
        self._last_entry_phases["t1_option_picked_ns"] = time.perf_counter_ns()
        return self._pick_best_option(direction, override_osi,
                                      override_bid, override_ask)

    def _pre_entry_record(self, signal, direction, osi, bid, ask,
                          trade_id) -> dict:
        score = float(getattr(signal, "score", 0.0))
        return {
            "bid": float(bid), "ask": float(ask),
            "mid": (float(bid) + float(ask)) / 2.0,
            "score": score,
        }

    def _on_entry_refused(self, signal, reason: str) -> None:
        log.warning("model002 entry refused: %s", reason)

    # ─────────────────────────────────────────────────────────────────
    # Strategy — arm the trade after a confirmed fill
    # ─────────────────────────────────────────────────────────────────

    def _arm_strategy(self, signal, direction: str, result, ctx: dict
                      ) -> None:
        """Fill confirmed, state OPEN. Build the cascade tracker, the
        TradeRecorder, the trade-log row and (live only) the broker
        disaster stop. Raises on a hard failure so the base
        emergency-flattens."""
        from project003.broker.accounting import TradeRecorder
        from project003.data import market_stream

        osi = self._active_osi
        trade_id = self._active_trade_id
        total = self._contracts
        avg_price = self._entry_price
        bid = float(ctx.get("bid", 0.0))
        ask = float(ctx.get("ask", 0.0))
        mid = float(ctx.get("mid", avg_price))
        score = float(ctx.get("score", 0.0))

        # Cascade tracker — the sole exit authority for this trade.
        self._cascade = Model002CascadeExit(
            entry_premium=float(avg_price),
            entry_epoch=self._entry_epoch,
            direction=direction,
        )

        # TradeRecorder + entry-decision audit row (best-effort).
        recorder = TradeRecorder("model002", trade_id, osi, direction)
        try:
            recorder.record_entry_decision(
                try_price=mid, aggressive_price=ask,
                bsm_fair_value=None, bid=bid, ask=ask, mid=mid,
                contracts=total, buying_power=0.0, day_prob=score,
                classifier_features={"xgb_score": score,
                                     "direction": direction,
                                     "model": "model002"},
            )
        except Exception:
            log.exception("model002 arm: record_entry_decision raised")
        self._recorder = recorder

        # Trade-log open row so the close-side UPDATE finds a row.
        try:
            from project003.broker.trade_logger import get_trade_log_db
            now_iso = dt.datetime.now(ET).isoformat()
            get_trade_log_db().record_trade_open(
                trade_id=trade_id, model="model002",
                direction=direction, option_symbol=osi,
                signal_time=now_iso, entry_time=now_iso,
                entry_price=avg_price, entry_bid=bid, entry_ask=ask,
                entry_mid=mid, entry_contracts=total,
                entry_spread_pct=round((ask - bid) / mid * 100, 2)
                                  if mid > 0 else 0,
                tsla_price_at_entry=market_stream.get_state().get("tsla_mid"),
                paper_bp_before=None, sizing_method="allocator",
                paper_mode=1 if self._paper_mode else 0,
            )
        except Exception:
            log.exception("model002 arm: trade_log open raised")

        # Broker-level disaster stop. Placed in both modes — it goes to
        # whichever gateway is active, same as the entry order.
        try:
            from project003.lifecycle.broker_stops import _create_algo_broker_stop
            _create_algo_broker_stop(
                trade_id=trade_id, osi_symbol=osi,
                qty=int(total), entry_price=float(avg_price),
            )
        except Exception:
            traceback.print_exc()
            try:
                from project003 import reliability as _rel
                _rel.alert(
                    "HIGH", "m002_disaster_stop_failed",
                    "model002 entry filled but broker disaster stop "
                    "could not be placed — cascade is the sole exit path",
                    trade_id=trade_id, osi_symbol=osi,
                    contracts=int(total),
                )
            except Exception:
                pass

        # Latency probe (best-effort).
        try:
            ph = self._last_entry_phases
            ph["t4_cascade_armed_ns"] = time.perf_counter_ns()
            t0 = ph.get("t0_signal_received_ns")
            if t0:
                ph["total_signal_to_armed_ms"] = round(
                    (ph["t4_cascade_armed_ns"] - t0) / 1e6, 2)
        except Exception:
            pass

        print(
            f"[MODEL002] {'PAPER' if self._paper_mode else 'LIVE'} ENTRY "
            f"ARMED: {osi} {direction.upper()} x{total} @ ${avg_price:.4f} "
            f"score={score:.3f} trade_id={trade_id} — cascade_30_80 "
            f"(target1=+{CASCADE_TARGET1_PCT:.0f}% "
            f"target2=+{CASCADE_TARGET2_PCT:.0f}% stop={CASCADE_STOP_PCT:.0f}%)"
        )

    # ─────────────────────────────────────────────────────────────────
    # Strategy — exit
    # ─────────────────────────────────────────────────────────────────

    def _strategy_on_option_tick(self, osi: str, bid: float, ask: float
                                 ) -> Optional[dict]:
        if self._state is not ModelState.OPEN:
            return None
        if osi != self._active_osi or bid <= 0 or ask <= 0:
            return None
        with self._lock:
            cascade = self._cascade
        if cascade is None or cascade.closed:
            return None
        mid = (bid + ask) / 2.0
        return cascade.on_tick(mid, time.time())

    def _strategy_force_close(self, option_mid: float) -> Optional[dict]:
        with self._lock:
            cascade = self._cascade
        if cascade is None or cascade.closed:
            return None
        return cascade.force_close("eod_force_close", option_mid)

    def _before_exit(self, result: dict, exit_pct: float):
        # model002 has no broker-stop pause dance — the cascade is the
        # exit authority and the disaster stop is just a backstop.
        return None

    def _on_exit_confirmed(self, exit_result, result: dict, bid: float,
                           ask: float, exit_pct: float) -> None:
        """A close was confirmed at IBKR. Strategy-side accounting:
        P&L log, trade-log close, recorder finalize, paper-BP sync."""
        entry_premium = float(self._entry_price)
        entry_epoch = float(self._entry_epoch)
        contracts = int(self._contracts)
        osi = self._active_osi
        trade_id = self._active_trade_id
        recorder = self._recorder
        cascade = self._cascade
        exit_reason = (result or {}).get("exit_reason", "exit")

        avg_exit = float(exit_result.avg_fill_price)
        pnl_dollar = float(exit_result.realized_pnl_dollars)
        pnl_pct = ((avg_exit - entry_premium) / entry_premium * 100.0
                   if entry_premium > 0 else 0.0)
        time_in_trade_s = time.time() - entry_epoch

        try:
            from project003.allocator import get_capital_allocator
            pool_after = get_capital_allocator().pool()
        except Exception:
            pool_after = 0.0

        print(
            f"[MODEL002] {'PAPER' if self._paper_mode else 'LIVE'} EXIT: "
            f"{osi} x{exit_result.contracts_filled} @ ${avg_exit:.4f} → "
            f"P&L=${pnl_dollar:+,.2f} ({pnl_pct:+.1f}%) reason={exit_reason} "
            f"elapsed={time_in_trade_s / 60.0:.1f}min "
            f"pool=${pool_after:,.2f}"
        )

        try:
            from project003.broker.trade_logger import get_trade_log_db
            get_trade_log_db().record_trade_close(
                trade_id,
                exit_time=dt.datetime.now(ET).isoformat(),
                exit_price=avg_exit, exit_reason=exit_reason,
                exit_mid=avg_exit, exit_bid=float(bid) or avg_exit,
                exit_ask=float(ask) or avg_exit,
                pnl_dollar=pnl_dollar, pnl_pct=pnl_pct,
                mfe_pct=float(cascade._peak_opt_pct) if cascade else 0.0,
                mae_pct=0.0, time_in_trade_s=float(time_in_trade_s),
                exit_fill_latency_ms=None, paper_bp_after=None,
            )
        except Exception:
            log.exception("model002 exit: record_trade_close raised")

        try:
            if recorder:
                recorder.finalize(
                    entry_time=dt.datetime.fromtimestamp(
                        entry_epoch, ET).isoformat(),
                    entry_price=entry_premium, entry_contracts=contracts,
                    exit_time=dt.datetime.now(ET).isoformat(),
                    exit_price=avg_exit, exit_reason=exit_reason,
                    pnl_dollar=pnl_dollar, pnl_pct=pnl_pct,
                    max_pnl_pct=float(cascade._peak_opt_pct) if cascade else 0.0,
                    min_pnl_pct=0.0, paper_mode=self._paper_mode,
                )
        except Exception:
            log.exception("model002 exit: recorder.finalize raised")

    def _mark_closed(self) -> None:
        with self._lock:
            if self._cascade is not None:
                self._cascade.mark_actually_closed()
            self._cascade = None
            self._recorder = None

    # ─────────────────────────────────────────────────────────────────
    # Restart recovery
    # ─────────────────────────────────────────────────────────────────

    def _infer_direction(self, row: dict) -> str:
        osi = row.get("osi_symbol") or ""
        # TSLA<exp>C<strike> = call → long; P = put → short.
        return "short" if (len(osi) >= 9 and "P" in osi[-9:-8]) else "long"

    def _rearm_strategy_on_recovery(self, row: dict) -> None:
        """Rebuild the cascade tracker for a position adopted from the
        registry. peak/target1 reset to conservative defaults — a real
        peak above target1 re-arms the trail naturally on the next
        tick."""
        with self._lock:
            self._cascade = Model002CascadeExit(
                entry_premium=self._entry_price,
                entry_epoch=self._entry_epoch,
                direction=self._active_direction,
            )
            self._recorder = None
        log.critical(
            "[MODEL002] cascade tracker rebuilt for recovered position "
            "%s (%dct @ $%.4f dir=%s) — cascade + EOD watchdog will manage "
            "it through close.",
            self._active_osi, self._contracts, self._entry_price,
            self._active_direction,
        )

    # ─────────────────────────────────────────────────────────────────
    # Operator force-entry (used by /api/model002/force-entry)
    # ─────────────────────────────────────────────────────────────────

    def force_entry(self, direction: str = "long", *,
                    allow_live: bool = False, bypass_halt: bool = False,
                    override_osi: Optional[str] = None,
                    override_bid: Optional[float] = None,
                    override_ask: Optional[float] = None,
                    contracts_override: Optional[int] = None) -> dict:
        """Operator-invoked force-entry. Bypasses the score threshold and
        the daily cap; fires through the SAME `submit_entry` pipeline as
        a score-driven entry.

        Live-mode gate: caller MUST set `allow_live=True` in the payload.
        Per-call sizing override (`contracts_override`): the cash-test
        rig hook — temporarily caps this call to N contracts regardless
        of the allocator's want_pct math. Restored after the call."""
        if not self._paper_mode and not allow_live:
            return {"status": "error",
                    "message": "force_entry refused: live mode requires "
                               "allow_live=True"}
        if direction not in ("long", "short"):
            return {"status": "error",
                    "message": f"bad direction: {direction!r}"}
        if self._state is not ModelState.CLOSED:
            return {"status": "error",
                    "message": "force_entry refused: position already active"}
        self._last_entry_phases = {
            "t0_signal_received_ns": time.perf_counter_ns(),
        }
        _prev_cap = self.contracts_cap
        if contracts_override is not None:
            self.contracts_cap = int(contracts_override)
        try:
            ok = self.submit_entry(
                direction, signal=_Signal(direction, 0.999),
                override_osi=override_osi, override_bid=override_bid,
                override_ask=override_ask, bypass_halt=bypass_halt,
                bypass_cap=True, operator=True,
            )
        finally:
            self.contracts_cap = _prev_cap
        if not ok:
            reason = self._last_entry_refusal or "unknown"
            return {
                "status": "error",
                "reason": reason,
                "message": f"force_entry refused: {reason}",
                "position_active": self.position_active,
            }
        return {
            "status": "ok",
            "position_active": True,
            "osi_symbol": self._active_osi,
            "contracts": int(self._contracts),
            "entry_premium": float(self._entry_price),
            "latency": dict(self._last_entry_phases),
        }

    # ─────────────────────────────────────────────────────────────────
    # Status
    # ─────────────────────────────────────────────────────────────────

    @property
    def _entry_premium(self) -> float:
        """Legacy alias — model002 UI routes read `_entry_premium`."""
        return self._entry_price

    @_entry_premium.setter
    def _entry_premium(self, v: float) -> None:
        self._entry_price = float(v)

    def _status_extra(self) -> dict:
        return {
            "scorer_loaded": self._scorer.loaded,
            "entry_premium": self._entry_price,
            "last_trigger_epoch": self._last_trigger_epoch,
            "threshold": ENTRY_THRESHOLD,
            "horizon_min": ENTRY_HORIZON_MIN,
        }


# ─────────────────────────────────────────────────────────────────────
# Singleton accessor
# ─────────────────────────────────────────────────────────────────────

_scheduler: Optional[Model002Scheduler] = None


def get_scheduler() -> Model002Scheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = Model002Scheduler()
    return _scheduler
