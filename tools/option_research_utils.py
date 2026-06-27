#!/usr/bin/env python3
"""Utilities for option symbol selection in offline research."""
from __future__ import annotations

import datetime as dt
from typing import Callable, Optional


def _preferred_steps(underlying: str, reference_price: float) -> list[float]:
    symbol = underlying.upper()
    explicit = {
        "SPY": [1.0, 0.5, 2.0, 5.0],
        "QQQ": [1.0, 0.5, 2.0, 5.0],
        "IWM": [1.0, 0.5, 2.0, 5.0],
        "TSLA": [2.5, 5.0, 1.0],
        "NVDA": [2.5, 1.0, 5.0],
        "AAPL": [2.5, 1.0, 5.0],
        "MSFT": [2.5, 1.0, 5.0],
        "META": [2.5, 5.0, 1.0],
        "AMZN": [2.5, 1.0, 5.0],
        "GOOG": [2.5, 1.0, 5.0],
        "AVGO": [5.0, 2.5, 10.0, 1.0],
        "PLTR": [1.0, 0.5, 2.5],
    }
    if symbol in explicit:
        return explicit[symbol]
    if reference_price < 50:
        return [1.0, 0.5, 2.5]
    if reference_price < 150:
        return [1.0, 2.5, 5.0]
    if reference_price < 400:
        return [2.5, 1.0, 5.0]
    return [5.0, 2.5, 1.0]


def candidate_strikes(
    *,
    underlying: str,
    reference_price: float,
    direction: str,
    max_offsets: int = 4,
) -> list[float]:
    side = direction.lower()
    if side not in {"long", "short"}:
        raise ValueError(f"unsupported direction: {direction}")

    offsets = [0]
    for step in range(1, max_offsets + 1):
        if side == "long":
            offsets.extend([step, -step])
        else:
            offsets.extend([-step, step])

    strikes: list[float] = []
    seen: set[float] = set()
    for increment in _preferred_steps(underlying, reference_price):
        base = round(reference_price / increment) * increment
        for off in offsets:
            strike = round(base + (off * increment), 3)
            if strike <= 0 or strike in seen:
                continue
            seen.add(strike)
            strikes.append(strike)
    return strikes


def _has_entry_coverage(option_bars: list, stock_bars: list, entry_bar_idx: int) -> bool:
    if entry_bar_idx >= len(stock_bars) or not option_bars:
        return False
    option_ts = {bar.timestamp for bar in option_bars}
    entry_ts = stock_bars[entry_bar_idx].timestamp
    if entry_ts in option_ts:
        return True
    if entry_bar_idx + 1 < len(stock_bars) and stock_bars[entry_bar_idx + 1].timestamp in option_ts:
        return True
    return False


def find_best_option_symbol(
    *,
    underlying: str,
    underlying_price: float,
    trade_date: dt.date,
    direction: str,
    stock_bars: list,
    fetch_option_bars: Callable[[str, dt.date], list],
    entry_bar_idx: int = 1,
    max_expiry_day_offset: int = 5,
) -> tuple[Optional[str], list, dt.date]:
    opt_type = "C" if direction.lower() == "long" else "P"
    for day_offset in range(max_expiry_day_offset + 1):
        exp_date = trade_date + dt.timedelta(days=day_offset)
        exp_str = exp_date.strftime("%y%m%d")
        for strike in candidate_strikes(
            underlying=underlying,
            reference_price=underlying_price,
            direction=direction,
        ):
            strike_str = f"{int(strike * 1000):08d}"
            symbol = f"{underlying.upper()}{exp_str}{opt_type}{strike_str}"
            try:
                bars = fetch_option_bars(symbol, trade_date)
            except Exception:
                bars = []
            if len(bars) < 5:
                continue
            if _has_entry_coverage(bars, stock_bars, entry_bar_idx):
                return symbol, bars, exp_date
    return None, [], trade_date
