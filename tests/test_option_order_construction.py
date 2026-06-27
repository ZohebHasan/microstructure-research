"""Static-enforcement test: option orders MUST be built via the typed
builders in `project003/broker/option_orders.py`.

Why this exists: on 2026-05-13 09:50 ET, model 001's cascade fired a
SELL via `LimitOrder("SELL", qty, price)` with `order.openClose = "C"
if is_exit else "O"`. The `is_exit` boolean evaluated False somewhere
in the chain; the SELL hit IBKR with `openClose=""`; IBKR's cash-
account risk engine read that as a naked-short attempt and silently
cancelled (Error 202, empty reason). The cascade thought it had
locked in +$251; the put was still held; TSLA closed above $440 by
EOD; the position expired worthless. **Loss: ~$740.**

The runtime guard in `order_invariant._place_option_order` would have
caught this — but the user's correct critique was that a guard is
admitting the design is broken. The fix is to make the bug
unreachable: every option order is built via a typed builder
(`buy_to_open_*`, `sell_to_close_*`) whose action and `openClose`
flag are inseparable in the function name.

This test enforces that contract by grepping the codebase. If a new
caller introduces `LimitOrder("SELL", ...)` outside the builders, the
test fails the build — the bug can't ship.
"""
from __future__ import annotations

import pathlib
import re


REPO = pathlib.Path(__file__).resolve().parents[1]
PROJECT_ROOT = REPO / "project003"
ALLOWED = {
    PROJECT_ROOT / "broker" / "option_orders.py",
}

# Matches `LimitOrder(`, `MarketOrder(`, `StopOrder(` — the raw
# ib_insync constructors. The builders are the only sanctioned
# wrappers; anything else is a regression.
PATTERN = re.compile(r"\b(LimitOrder|MarketOrder|StopOrder)\(")

# H12 extension (2026-05-13 audit): also catch the assignment pattern
# `something.openClose = "..."`. The original test only flagged the
# constructor name `LimitOrder(`; aliased imports like
# `from ib_insync import LimitOrder as _LO` then bypassed it via
# `_LO("SELL", ...)`. By banning `openClose =` everywhere except the
# builders, we kill the entire class of "build raw order, set flag
# manually" pattern regardless of alias.
OPEN_CLOSE_PATTERN = re.compile(r"\.openClose\s*=")


def test_no_raw_option_order_construction_outside_builders():
    """Walk every .py under project003/ and confirm no raw option-order
    constructor is invoked outside `option_orders.py`."""
    violations: list[str] = []
    for path in PROJECT_ROOT.rglob("*.py"):
        if path in ALLOWED:
            continue
        if "__pycache__" in path.parts:
            continue
        try:
            text = path.read_text(errors="ignore")
        except Exception:
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            stripped = line.lstrip()
            # Allow comments and string literals to mention the names;
            # only flag actual invocations.
            if stripped.startswith("#"):
                continue
            if PATTERN.search(line):
                # Skip lines that are clearly inside a string literal
                # by checking they aren't between quotes containing the
                # match. Simple heuristic — `'LimitOrder'` or
                # `"MarketOrder"` should not trip the check.
                no_strings = re.sub(r'"[^"]*"|\'[^\']*\'', "", line)
                if PATTERN.search(no_strings):
                    rel = path.relative_to(REPO)
                    violations.append(f"  {rel}:{line_no}: {stripped[:100]}")

    assert not violations, (
        "Raw option-order construction outside "
        "project003/broker/option_orders.py — this is the exact failure "
        "mode that caused the 2026-05-13 $740 loss (cascade SELL hit "
        "IBKR with openClose='' → Error 202 silent cancel). Use "
        "buy_to_open_limit / sell_to_close_limit / sell_to_close_market "
        "/ sell_to_close_stop / buy_to_open_market from broker.option_"
        "orders instead.\n\nViolations:\n" + "\n".join(violations)
    )


def test_no_openclose_assignment_outside_builders():
    """H12: any `.openClose = "X"` assignment outside the builders is
    a regression vector — it means somebody built a raw order and is
    setting the flag manually, exactly the pattern aliased imports
    used to slip past the constructor-name regex."""
    violations: list[str] = []
    for path in PROJECT_ROOT.rglob("*.py"):
        if path in ALLOWED:
            continue
        if "__pycache__" in path.parts:
            continue
        try:
            text = path.read_text(errors="ignore")
        except Exception:
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            if OPEN_CLOSE_PATTERN.search(line):
                no_strings = re.sub(r'"[^"]*"|\'[^\']*\'', "", line)
                if OPEN_CLOSE_PATTERN.search(no_strings):
                    rel = path.relative_to(REPO)
                    violations.append(f"  {rel}:{line_no}: {stripped[:100]}")
    assert not violations, (
        "Manual `openClose = ...` assignment outside "
        "project003/broker/option_orders.py — typed builders bind "
        "openClose to the order intent inseparably. Constructing a raw "
        "order then setting the flag is the same anti-pattern that "
        "caused the 2026-05-13 silent SELL loss.\n\nViolations:\n" +
        "\n".join(violations)
    )


def test_builders_are_importable_and_have_required_flag():
    """Sanity check: every builder returns an order with the right
    action AND the right openClose flag.

    M3 fix (2026-05-13 audit): the original test called
    `pytest.importorskip("ib_insync")` and silently skipped in CI, so
    the very contract that prevents the $740 silent-SELL loss was
    UNVERIFIED at runtime. We now inject a tiny ib_insync stub when
    the real package isn't available, so the test runs the actual
    code path that sets `action` and `openClose` rather than skipping.
    """
    import sys
    import types

    injected = False
    if "ib_insync" not in sys.modules:
        # Minimal stub: just LimitOrder/MarketOrder/StopOrder classes
        # that store the args our builders care about.
        stub = types.ModuleType("ib_insync")

        class _LimitOrder:
            def __init__(self, action, qty, limit_price, tif="DAY"):
                self.action = action
                self.totalQuantity = qty
                self.lmtPrice = limit_price
                self.tif = tif

        class _MarketOrder:
            def __init__(self, action, qty):
                self.action = action
                self.totalQuantity = qty
                self.tif = "DAY"

        class _StopOrder:
            def __init__(self, action, qty, stop_price, tif="DAY"):
                self.action = action
                self.totalQuantity = qty
                self.auxPrice = stop_price
                self.tif = tif

        stub.LimitOrder = _LimitOrder
        stub.MarketOrder = _MarketOrder
        stub.StopOrder = _StopOrder
        sys.modules["ib_insync"] = stub
        injected = True

    try:
        from project003.broker.option_orders import (
            buy_to_open_limit,
            sell_to_close_limit,
            buy_to_open_market,
            sell_to_close_market,
            sell_to_close_stop,
        )
        o = buy_to_open_limit(1, 5.00)
        assert o.action == "BUY" and o.openClose == "O"
        o = sell_to_close_limit(1, 5.00)
        assert o.action == "SELL" and o.openClose == "C"
        o = buy_to_open_market(1)
        assert o.action == "BUY" and o.openClose == "O"
        o = sell_to_close_market(1)
        assert o.action == "SELL" and o.openClose == "C"
        o = sell_to_close_stop(1, 4.50)
        assert o.action == "SELL" and o.openClose == "C"
    finally:
        if injected:
            sys.modules.pop("ib_insync", None)
