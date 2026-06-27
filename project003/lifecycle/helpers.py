"""Pure formatting + math helpers used across the manual desk.

Zero `self`, zero shared state — safe to call from any thread, safe to
unit-test in isolation.
"""
from __future__ import annotations


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


def _fmt_compact_volume(value: float) -> str:
    if value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.2f}B"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}K"
    return str(int(value))


def _market_control_label(pct: int) -> tuple[str, str]:
    if pct >= 90:
        return f"Extreme Bull ({pct}%)", "positive"
    if pct >= 70:
        return f"Strong Bull ({pct}%)", "positive"
    if pct >= 55:
        return f"Bull ({pct}%)", "positive"
    bear_pct = 100 - pct
    if pct <= 10:
        return f"Extreme Bear ({bear_pct}%)", "negative"
    if pct <= 30:
        return f"Strong Bear ({bear_pct}%)", "negative"
    if pct <= 45:
        return f"Bear ({bear_pct}%)", "negative"
    return f"Mixed ({pct}%)", "warning"


def _absolute_market_score(regime_state) -> float:
    """Sign-corrected market score — positive when the regime engine
    agrees with our long lean, negative when it disagrees."""
    score = float(getattr(regime_state, "score", 0.0) or 0.0)
    direction = getattr(regime_state, "direction", "long")
    return -score if direction == "short" else score


def _fill_to_dict(fill) -> dict:
    """Normalise a `FillResult` (or any duck-typed equivalent) to a
    JSON-friendly dict for UI / SSE / trade log emission."""
    return {
        "broker": getattr(fill, "broker", None),
        "success": bool(getattr(fill, "success", False)),
        "order_id": getattr(fill, "order_id", None),
        "qty": int(getattr(fill, "filled_qty", 0) or 0),
        "price": float(getattr(fill, "filled_price", 0.0) or 0.0),
        "latency_ms": float(getattr(fill, "latency_ms", 0.0) or 0.0),
        "phase": getattr(fill, "phase", None),
        "error": getattr(fill, "error", None),
        "unconfirmed": bool(getattr(fill, "unconfirmed", False)),
    }
