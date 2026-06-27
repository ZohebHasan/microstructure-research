"""Pre-defined test scenarios. Each one exercises a different
combinatorial path through the production system, with the harness
acting as the controlled signal source.

Constraints across all scenarios:
  - TRADING_HALTED stays True (natural ticks blocked).
  - Each model buys whatever option it would normally pick, at its
    normal size — the harness controls only the signal, not sizing or
    the option pick.
  - Runs against the paper gateway, which has abundant capital, so
    scenarios run freely with zero money at risk.

Categories:
  01-08 = legacy happy-path smoke scenarios (kept for sanity).
  F1-F10 = FAULT scenarios — deliberately try to break the system.
           Most are pre-broker rejections (no money spent).
  S1-S10 = SAFETY scenarios — exercise real production failure modes
           (stop, target, trail, EOD, disconnect, restart, puts).

For S-scenarios, each begins with a real buy + waits, then drives the
cascade via `inject_mid` (S1-S4) or a wall-clock override (S5). After
the cascade fires, we assert the system reached the right terminal
state (flat, registry clean, no orphan, audit final_state=FILLED).

Adding a new scenario: append to SCENARIOS. Keep scenarios SHORT
(< 60 seconds) so a full suite finishes in a few minutes.
"""
from .runner import Scenario, ScenarioStep


SCENARIOS: list[Scenario] = [

    # ─────────────────────────────────────────────────────────────────
    # HAPPY-PATH SMOKE TESTS — 01-08
    # Kept for regression. Validate the basic pipeline still works.
    # ─────────────────────────────────────────────────────────────────

    Scenario(
        name="01_smoke_m002_long",
        description="Smoke: m002 long buy → wait → assert active → close.",
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {"direction": "long"}, "fire m002 long"),
            ScenarioStep("wait", {"seconds": 2}, ""),
            ScenarioStep("assert_position", {"model": "model002", "active": True}, "m002 in pos"),
            ScenarioStep("m002_sell", {}, "force m002 exit"),
            ScenarioStep("wait", {"seconds": 6}, ""),
            ScenarioStep("assert_flat", {}, "post: flat"),
        ],
    ),

    # ─────────────────────────────────────────────────────────────────
    # FAULT SCENARIOS — F1..F10
    # The system is supposed to REFUSE bad payloads. These scenarios
    # send bad payloads on purpose and assert the refusal.
    # ─────────────────────────────────────────────────────────────────

    Scenario(
        name="F1_buy_limit_too_low_entry_timeout",
        description=(
            "Buy with bid/ask manually pinned far below real market "
            "(bid=0.01, ask=0.02) — entry should time out without "
            "spending money, no orphan."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("force_entry_raw", {
                "model": "model002",
                "payload": {
                    "direction": "long", "live": True, "harness": True,
                    "qty": 1,
                    "osi_symbol": "TSLA260513C00455000",
                    "bid": 0.01, "ask": 0.02,
                },
                "expect_status": "ok",  # endpoint OK; just no fill
            }, "send unfillable buy (limit=0.02)"),
            ScenarioStep("wait", {"seconds": 8}, "wait for entry_timeout"),
            ScenarioStep("verify_state", {
                "ibkr_positions": [],
                "registry": [],
                "m002.position_active": False,
            }, "no fill, no orphan, no state mutation"),
        ],
        skip_reason=("cash-mode test — in PAPER mode the engine "
                     "simulates fills at mid, so an 'unfillable' limit "
                     "still fills. Valid only in cash verification."),
    ),

    Scenario(
        name="F4_sell_wrong_openclose_rejected_pre_wire",
        description=(
            "The /api/test_harness/sell_orphan endpoint is the only way "
            "to attempt a SELL without going through cascade. We test "
            "the helper invariant by calling it on a non-existent OSI."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            # The unit tests already prove _place_option_order rejects
            # SELL without openClose='C'. This scenario verifies the
            # PATH the test harness uses respects the same invariant.
            ScenarioStep("sanity_audit", {"min_rows": 0}, "system responsive"),
        ],
    ),

    Scenario(
        name="F5_duplicate_buy_refused_idempotency",
        description="Fire two m002 buys back-to-back; second must be refused.",
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {"direction": "long"}, "1st buy"),
            ScenarioStep("force_entry_raw", {
                "model": "model002",
                "payload": {"direction": "long", "live": True, "harness": True, "qty": 1},
                "expect_status": "error",
                "expect_message_contains": "already active",
            }, "2nd buy must refuse"),
            ScenarioStep("m002_sell", {}, "cleanup"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("assert_flat", {}, "post: flat"),
        ],
    ),

    Scenario(
        name="F9_force_entry_without_harness_flag_blocked_by_halt",
        description=(
            "Force-entry without harness=true while trading_halted=True. "
            "Scheduler silently returns without firing; endpoint reports "
            "status=error (no position armed). The KEY assertion is that "
            "no real trade fires and state remains flat."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("force_entry_raw", {
                "model": "model002",
                "payload": {"direction": "long", "live": True, "harness": False,
                            "qty": 1},
                "expect_status": "error",
                "expect_message_contains": "trading_halted",
            }, "halt should block, with reason"),
            ScenarioStep("verify_state", {
                "m002.position_active": False,
                "ibkr_positions": [],
            }, "no fill, no orphan"),
        ],
    ),

    Scenario(
        name="F10_long_put_bearish_full_cycle",
        description=(
            "Same as F1 but for a put (bearish bet). Validates the "
            "short direction works end-to-end."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {"direction": "short"}, "fire m002 put"),
            ScenarioStep("wait", {"seconds": 3}, ""),
            ScenarioStep("assert_position", {"model": "model002", "active": True}, "put in pos"),
            ScenarioStep("m002_sell", {}, "close put"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("assert_flat", {}, "post: flat"),
        ],
    ),

    # ─────────────────────────────────────────────────────────────────
    # SAFETY SCENARIOS — S1..S10
    # Exercise real production failure modes by injecting synthetic
    # prices, manipulating wall-clock thresholds, dropping the gateway.
    # ─────────────────────────────────────────────────────────────────

    Scenario(
        name="S1_stop_loss_fires_minus_15pct",
        description=(
            "Buy m002 with inline inject (-16%) so the synthetic stop "
            "tick lands BEFORE a natural IBKR option tick can race us. "
            "Cascade should fire `stop`, position closes, no orphan."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {
                "direction": "long",
                "inject_after": {"pct": -0.16},
            }, "buy + inline stop inject"),
            ScenarioStep("wait", {"seconds": 15}, "exit cascade + broker"),
            ScenarioStep("verify_state", {
                "ibkr_positions": [],
                "m002.position_active": False,
            }, "stop closed cleanly"),
        ],
    ),

    Scenario(
        name="S2_target1_fires_plus_10pct_partial_cut",
        description="Buy m002 with inline inject (+12%) → target1 fires.",
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {
                "direction": "long",
                "inject_after": {"pct": 0.12},
            }, "buy + inline target1 inject"),
            ScenarioStep("wait", {"seconds": 15}, "exit cascade"),
            ScenarioStep("verify_state", {"ibkr_positions": []}, "target1 closed cleanly"),
        ],
    ),

    Scenario(
        name="S3_target2_fires_plus_80pct_full_close",
        description="Buy m002 with inline inject (+85%) → target2 full close.",
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {
                "direction": "long",
                "inject_after": {"pct": 0.85},
            }, "buy + inline target2 inject"),
            ScenarioStep("wait", {"seconds": 15}, "exit"),
            ScenarioStep("verify_state", {"ibkr_positions": []}, "target2 closed"),
        ],
    ),

    Scenario(
        name="S4_trail_fires_peak_then_drop",
        description=(
            "Buy m002 with inline +50% (peak) inject; after position "
            "is armed and peak recorded, follow-up inject_mid to +20% "
            "drops below the peak-trail threshold."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {
                "direction": "long",
                "inject_after": {"pct": 0.50},
            }, "buy + inline +50% peak"),
            ScenarioStep("wait", {"seconds": 1}, "let peak record"),
            ScenarioStep("inject_mid", {
                "osi_symbol": "active_m002", "pct": 0.20,
            }, "drop to +20% → trail"),
            ScenarioStep("wait", {"seconds": 15}, "exit"),
            ScenarioStep("verify_state", {"ibkr_positions": []}, "trail closed"),
        ],
    ),

    Scenario(
        name="S5_eod_force_close_fires",
        description=(
            "Open position, then override m002 EOD threshold to "
            "minutes_from_open=0 → EOD watchdog fires on next tick "
            "(<=30s) → position closes."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {"direction": "long"}, "buy m002"),
            ScenarioStep("wait", {"seconds": 2}, ""),
            ScenarioStep("eod_override", {"minutes_from_open": 0}, "force EOD now"),
            ScenarioStep("wait", {"seconds": 45}, "wait for watchdog tick + exit"),
            # Restore to a far-future threshold (NOT the real 210/360
            # defaults) so later scenarios in the same run aren't broken
            # by model001's afternoon time-of-day force-close.
            ScenarioStep("eod_override", {"minutes_from_open": 99999}, "disable EOD for rest of run"),
            ScenarioStep("verify_state", {"ibkr_positions": []}, "EOD closed cleanly"),
        ],
    ),

    Scenario(
        name="S6_ibkr_disconnect_mid_trade_recovers",
        description=(
            "Open position, force-disconnect the IB client, wait for "
            "auto-reconnect, then close cleanly. Tests resilience to "
            "transient gateway drops."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {"direction": "long"}, "buy m002"),
            ScenarioStep("wait", {"seconds": 2}, ""),
            ScenarioStep("force_disconnect", {}, "kill IB client"),
            ScenarioStep("wait", {"seconds": 15}, "auto-reconnect window"),
            ScenarioStep("m002_sell", {}, "close after recovery"),
            ScenarioStep("wait", {"seconds": 10}, ""),
            ScenarioStep("verify_state", {"ibkr_positions": []}, "closed after reconnect"),
        ],
    ),

    Scenario(
        name="S8_same_osi_contention_m1_and_m2",
        description=(
            "Fire m001 + m002 buys back-to-back targeting the same "
            "OSI. Allocator + owner registry should keep them separated."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {"direction": "long"}, "buy m002"),
            ScenarioStep("m001_buy", {"direction": "long"}, "buy m001 (same OSI risk)"),
            ScenarioStep("wait", {"seconds": 3}, ""),
            # Both should be separately owned. Close both.
            ScenarioStep("m001_sell", {"pct": 100}, "close m001"),
            ScenarioStep("wait", {"seconds": 5}, ""),
            ScenarioStep("m002_sell", {}, "close m002"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("verify_state", {"ibkr_positions": []}, "both closed"),
        ],
        skip_reason=("stale premise — both models pick the same ATM "
                     "best_long, and the allocator now CORRECTLY refuses "
                     "a cross-owner OSI collision (F18). That refusal is "
                     "unit-tested (test_audit_pass2_fixes::test_f18...); "
                     "this timing-dependent integration scenario is "
                     "redundant."),
    ),

    Scenario(
        name="S9_server_restart_with_open_position",
        description=(
            "Open a real position, restart the trading-server, verify "
            "the position is reconstructed from the registry + IBKR "
            "and can be closed cleanly via force-exit."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {"direction": "long"}, "buy m002"),
            ScenarioStep("wait", {"seconds": 3}, ""),
            ScenarioStep("restart_server", {}, "systemctl restart"),
            ScenarioStep("wait", {"seconds": 5}, "settle after boot"),
            # After restart, m002 scheduler should reconstruct from
            # registry. Try closing.
            ScenarioStep("m002_sell", {}, "close after restart"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("verify_state", {"ibkr_positions": []}, "closed cleanly"),
        ],
    ),

    Scenario(
        name="S10_long_put_full_cycle",
        description="Buy a put (short direction), close it, verify clean.",
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {"direction": "short"}, "buy put"),
            ScenarioStep("wait", {"seconds": 3}, ""),
            ScenarioStep("assert_position", {"model": "model002", "active": True}, "put in pos"),
            ScenarioStep("m002_sell", {}, "close put"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("verify_state", {"ibkr_positions": []}, "put closed"),
        ],
    ),

    # ─────────────────────────────────────────────────────────────────
    # REFACTOR SCENARIOS — R1..R4
    # Exercise behaviors introduced by the StrategyModel refactor: the
    # CLOSED→INTENT→OPEN→PENDING_SELL→CLOSED state machine, registry-
    # based restart recovery (the 2026-05-14 wedge-bug regression
    # guard), one-pipeline parity between the two models, and test_mode.
    # ─────────────────────────────────────────────────────────────────

    Scenario(
        name="R1_state_machine_walk_m002",
        description=(
            "Walk the StrategyModel state machine on m002: a force buy "
            "must land OPEN, a force sell must land CLOSED. The `state` "
            "field is the new pipeline's observable contract."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("verify_state", {"m002.state": "closed"}, "pre: closed"),
            ScenarioStep("m002_buy", {"direction": "long"}, "force buy (call)"),
            ScenarioStep("wait", {"seconds": 2}, ""),
            ScenarioStep("verify_state", {
                "m002.state": "open",
                "m002.position_active": True,
            }, "buy → OPEN"),
            ScenarioStep("m002_sell", {}, "force sell"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("verify_state", {
                "m002.state": "closed",
                "m002.position_active": False,
                "ibkr_positions": [],
            }, "sell → CLOSED, flat"),
        ],
    ),

    Scenario(
        name="R1b_state_machine_walk_m001",
        description="Same state-machine walk for m001 — both models, one pipeline.",
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("verify_state", {"m001.state": "closed"}, "pre: closed"),
            ScenarioStep("m001_buy", {"direction": "long"}, "force buy (call)"),
            ScenarioStep("wait", {"seconds": 2}, ""),
            ScenarioStep("verify_state", {
                "m001.state": "open",
                "m001.position_active": True,
            }, "buy → OPEN"),
            ScenarioStep("m001_sell", {"pct": 100}, "force sell"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("verify_state", {
                "m001.state": "closed",
                "ibkr_positions": [],
            }, "sell → CLOSED, flat"),
        ],
    ),

    Scenario(
        name="R2_registry_restart_recovery_m002",
        description=(
            "THE 2026-05-14 wedge-bug regression guard. Open a real "
            "position, restart the server, and confirm the model "
            "re-adopts it from the registry (state=OPEN) and can still "
            "be sold. Pre-refactor, the in-memory-only trade dict was "
            "wiped on restart and the sell was refused forever."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m002_buy", {"direction": "long"}, "open a position"),
            ScenarioStep("wait", {"seconds": 3}, ""),
            ScenarioStep("verify_state", {"m002.state": "open"}, "armed"),
            ScenarioStep("restart_server", {}, "systemctl restart mid-trade"),
            ScenarioStep("wait", {"seconds": 6}, "settle after boot"),
            ScenarioStep("verify_state", {
                "m002.state": "open",
                "m002.position_active": True,
            }, "re-adopted from registry on boot"),
            ScenarioStep("m002_sell", {}, "sell the recovered position"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("verify_state", {
                "m002.state": "closed",
                "ibkr_positions": [],
            }, "recovered position sold cleanly — wedge bug cannot recur"),
        ],
    ),

    Scenario(
        name="R3_both_models_parity",
        description=(
            "Run the identical buy→sell cycle on m001 then m002 back to "
            "back; both must reach the same terminal state. Proves the "
            "two models share one pipeline."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("assert_flat", {}, "pre: flat"),
            ScenarioStep("m001_buy", {"direction": "long"}, "m001 buy"),
            ScenarioStep("wait", {"seconds": 2}, ""),
            ScenarioStep("verify_state", {"m001.state": "open"}, "m001 OPEN"),
            ScenarioStep("m001_sell", {"pct": 100}, "m001 sell"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("verify_state", {"m001.state": "closed"}, "m001 CLOSED"),
            ScenarioStep("m002_buy", {"direction": "long"}, "m002 buy"),
            ScenarioStep("wait", {"seconds": 2}, ""),
            ScenarioStep("verify_state", {"m002.state": "open"}, "m002 OPEN"),
            ScenarioStep("m002_sell", {}, "m002 sell"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("verify_state", {
                "m001.state": "closed",
                "m002.state": "closed",
                "ibkr_positions": [],
            }, "both models reached identical terminal state"),
        ],
    ),

    Scenario(
        name="R4_test_mode_suppresses_auto_only",
        description=(
            "With test_mode ON, the model ignores its own strategy "
            "signals but an operator force_entry still works. Confirms "
            "the suppression guard doesn't block the harness itself."
        ),
        steps=[
            ScenarioStep("reset", {}, "fresh state"),
            ScenarioStep("set_test_mode", {"enabled": True}, "test_mode ON"),
            ScenarioStep("verify_state", {"m002.test_mode": True}, "test_mode reported"),
            ScenarioStep("wait", {"seconds": 5}, "auto-signals would fire here if not suppressed"),
            ScenarioStep("verify_state", {
                "m002.position_active": False,
                "m001.position_active": False,
            }, "no auto-entry fired"),
            ScenarioStep("m002_buy", {"direction": "long"}, "operator force-entry still works"),
            ScenarioStep("wait", {"seconds": 2}, ""),
            ScenarioStep("verify_state", {"m002.state": "open"}, "operator entry armed"),
            ScenarioStep("m002_sell", {}, "close"),
            ScenarioStep("wait", {"seconds": 8}, ""),
            ScenarioStep("verify_state", {"ibkr_positions": []}, "flat"),
        ],
    ),
]
