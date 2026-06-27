"""Test Harness — scripted scenario runner that exercises the full
trading pipeline with the system HALTED.

When MH_TEST_HARNESS=1 + TRADING_HALTED=True:
  - Models can NOT fire signals naturally (halt blocks tick-driven path).
  - The harness explicitly invokes force-entry / force-exit, bypassing the
    halt check ONLY when the request carries `harness=true` AND the env
    var is set.
  - Every order goes through the same allocator → broker → registry →
    cascade path that production uses. The ONLY thing the harness
    controls is WHEN a signal fires — sizing, option pick, and execution
    are all the system's default behaviour.
  - Runs against the paper gateway. Paper has abundant capital, so there
    is no cost cap and no special "cheap option" picker — each model
    buys whatever option it would normally pick, at its normal size.

The point: prove that all the combinatorial paths (m001 alone, m002 alone,
both serial, both parallel, interleaved, with cancels, with disconnects)
work end-to-end, exercising the real system with zero money at risk.

Logs to `project003/runtime/test_harness.jsonl`. Each scenario records
start/step/end events with timestamps and pass/fail.
"""
from .runner import (
    Scenario,
    ScenarioStep,
    HarnessRunner,
    get_runner,
    run_scenario,
    run_all_scenarios,
)
from .scenarios import SCENARIOS

__all__ = [
    "Scenario",
    "ScenarioStep",
    "HarnessRunner",
    "get_runner",
    "run_scenario",
    "run_all_scenarios",
    "SCENARIOS",
]
