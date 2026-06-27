"""Trade-session record helpers.

Builds the per-trade detail payload that the dashboard + accounting
pages render. Pure-ish: no external mutation, only consumes a record
dict (from manual.trade_journal) and projects it into a UI-friendly
shape with synthesized tranche windows + post-trigger move stats.

Underscored helpers (`_safe_float`, `_duration_seconds`,
`_snapshot_points_from_record`, etc.) are exported under the same
names so routes/trades.py can import them by their original symbol.
"""
from __future__ import annotations

import datetime
import time
from typing import Optional


from project003.services.formatters import iso_to_epoch


def _humanize_signal_type(kind: str) -> str:
    """Render a snake_case signal type as space-separated words."""
    text = str(kind or "").replace("_", " ").strip()
    return text or "event"


def _safe_float(value, default: Optional[float] = None) -> Optional[float]:
    try:
        return float(value)
    except Exception:
        return default


def _weighted_fill_price(fills: list[dict]) -> Optional[float]:
    total_qty = 0
    total_value = 0.0
    for fill in fills or []:
        if not fill.get("success"):
            continue
        qty = int(fill.get("qty", 0) or 0)
        price = _safe_float(fill.get("price"), None)
        if qty <= 0 or price is None or price <= 0:
            continue
        total_qty += qty
        total_value += price * qty
    if total_qty <= 0:
        return None
    return round(total_value / total_qty, 4)


def _duration_seconds(started_at: Optional[str], ended_at: Optional[str]) -> Optional[float]:
    start_ts = iso_to_epoch(started_at)
    end_ts = iso_to_epoch(ended_at)
    if start_ts is None:
        return None
    if end_ts is None:
        end_ts = time.time()
    return max(round(end_ts - start_ts, 2), 0.0)


def _snapshot_points_from_record(record: dict) -> list[dict]:
    points = []
    for signal in record.get("signals") or []:
        snap = None
        kind = str(signal.get("type") or "")
        if kind == "tranche_signal":
            snap = signal.get("snapshot") or {}
        else:
            payload = signal.get("payload") or {}
            if isinstance(payload, dict) and any(
                key in payload for key in ("pnl_pct", "max_pnl_pct", "regime", "trade_state")
            ):
                snap = payload
        if not isinstance(snap, dict):
            continue
        pnl_pct = _safe_float(snap.get("pnl_pct"), None)
        ts = signal.get("timestamp")
        ts_epoch = iso_to_epoch(ts)
        if pnl_pct is None or ts_epoch is None:
            continue
        points.append({
            "timestamp": ts,
            "ts_epoch": ts_epoch,
            "source": kind,
            "pnl_pct": pnl_pct,
            "max_pnl_pct": _safe_float(snap.get("max_pnl_pct"), None),
            "regime": snap.get("regime"),
            "trade_state": snap.get("trade_state"),
            "flow_pct": _safe_float(snap.get("flow_pct"), None),
            "flow_pct_today": _safe_float(snap.get("flow_pct_today"), None),
            "session_volume_ratio": _safe_float(snap.get("session_volume_ratio"), None),
            "snapshot": snap,
        })
    points.sort(key=lambda item: item["ts_epoch"])
    return points


def _post_move_window(snapshot_points: list[dict], *, after_ts: Optional[str], base_pnl: Optional[float]) -> Optional[dict]:
    after_epoch = iso_to_epoch(after_ts)
    if after_epoch is None or base_pnl is None:
        return None
    later = [point for point in snapshot_points if point.get("ts_epoch") and point["ts_epoch"] > after_epoch]
    later_pnls = [float(point["pnl_pct"]) for point in later if point.get("pnl_pct") is not None]
    if not later_pnls:
        return None
    best = max(later_pnls)
    worst = min(later_pnls)
    return {
        "best_pnl_pct": round(best, 2),
        "worst_pnl_pct": round(worst, 2),
        "upside_after_pct": round(best - base_pnl, 2),
        "drawdown_after_pct": round(worst - base_pnl, 2),
    }


def _timeline_events_from_record(record: dict) -> list[dict]:
    events: list[dict] = []
    for fill in (record.get("entry") or {}).get("fills") or []:
        qty = int(fill.get("qty", 0) or 0)
        price = _safe_float(fill.get("price"), None)
        broker = fill.get("broker") or "broker"
        detail = f'{broker} {qty} @ {price:.2f}' if price is not None else f"{broker} {qty}"
        events.append({
            "timestamp": fill.get("timestamp"),
            "kind": "entry_fill",
            "label": "entry fill",
            "tranche": None,
            "reason": fill.get("phase"),
            "detail": detail,
            "broker": broker,
            "qty": qty,
            "price": price,
        })

    for signal in record.get("signals") or []:
        kind = str(signal.get("type") or "")
        if kind != "tranche_signal":
            continue
        event = {
            "timestamp": signal.get("timestamp"),
            "kind": kind,
            "label": _humanize_signal_type(kind),
            "tranche": signal.get("tranche"),
            "reason": signal.get("reason"),
            "detail": None,
        }
        snap = signal.get("snapshot") if kind == "tranche_signal" else None
        payload = signal.get("payload") if kind != "tranche_signal" else None
        source = snap if isinstance(snap, dict) else payload if isinstance(payload, dict) else {}
        if isinstance(source, dict):
            pnl_pct = _safe_float(source.get("pnl_pct"), None)
            max_pnl_pct = _safe_float(source.get("max_pnl_pct"), None)
            if pnl_pct is not None:
                event["pnl_pct"] = round(pnl_pct, 2)
            if max_pnl_pct is not None:
                event["max_pnl_pct"] = round(max_pnl_pct, 2)
            if source.get("regime") is not None:
                event["regime"] = source.get("regime")
            if source.get("trade_state") is not None:
                event["trade_state"] = source.get("trade_state")
            if source.get("flow_pct") is not None:
                event["flow_pct"] = round(_safe_float(source.get("flow_pct"), 0.0) or 0.0, 1)
            if source.get("flow_pct_today") is not None:
                event["flow_pct_today"] = round(_safe_float(source.get("flow_pct_today"), 0.0) or 0.0, 1)
            if source.get("session_volume_ratio") is not None:
                event["session_volume_ratio"] = round(_safe_float(source.get("session_volume_ratio"), 0.0) or 0.0, 2)
        if kind == "tranche_signal":
            event["label"] = f'{signal.get("tranche", "?")} trigger'
            event["detail"] = signal.get("reason")
        events.append(event)

    for fill in ((record.get("exits") or {}).get("fills") or []):
        qty = int(fill.get("qty", 0) or 0)
        price = _safe_float(fill.get("price"), None)
        broker = fill.get("broker") or "broker"
        detail = f'{broker} {qty} @ {price:.2f}' if price is not None else f"{broker} {qty}"
        events.append({
            "timestamp": fill.get("timestamp"),
            "kind": "exit_fill",
            "label": f'{fill.get("tranche", "?")} exit fill',
            "tranche": fill.get("tranche"),
            "reason": fill.get("reason"),
            "detail": detail,
            "broker": broker,
            "qty": qty,
            "price": price,
        })

    closed_at = record.get("closed_at")
    if closed_at:
        events.append({
            "timestamp": closed_at,
            "kind": "session_closed",
            "label": "session closed",
            "tranche": None,
            "reason": ((record.get("summary") or {}).get("close_reason")),
            "detail": ((record.get("summary") or {}).get("close_type")),
        })

    for index, event in enumerate(events):
        event["ts_epoch"] = iso_to_epoch(event.get("timestamp"))
        event["_order"] = index
    events.sort(key=lambda item: ((item.get("ts_epoch") or 0.0), item["_order"]))
    for event in events:
        event.pop("_order", None)
    return events


def _build_trade_session_summary(record: dict, *, active: bool = False) -> dict:
    summary = record.get("summary") or {}
    entry = record.get("entry") or {}
    return {
        "trade_id": record.get("trade_id"),
        "active": active,
        "status": record.get("status"),
        "direction": record.get("direction"),
        "option_symbol": record.get("option_symbol"),
        "created_at": record.get("created_at") or entry.get("started_at"),
        "closed_at": record.get("closed_at"),
        "duration_s": _duration_seconds(record.get("created_at") or entry.get("started_at"), record.get("closed_at")),
        "entry_contracts": int(summary.get("entry_contracts", 0) or 0),
        "exit_contracts": int(summary.get("exit_contracts", 0) or 0),
        "avg_entry_price": _safe_float(summary.get("avg_entry_price"), 0.0) or 0.0,
        "avg_exit_price": _safe_float(summary.get("avg_exit_price"), 0.0) or 0.0,
        "realized_pnl_dollar": _safe_float(summary.get("realized_pnl_dollar"), 0.0) or 0.0,
        "realized_pnl_pct": _safe_float(summary.get("realized_pnl_pct"), 0.0) or 0.0,
        "close_type": summary.get("close_type"),
        "close_reason": summary.get("close_reason"),
    }


def _build_trade_session_detail(record: dict, *, active: bool = False) -> dict:
    session = _build_trade_session_summary(record, active=active)
    engine = record.get("engine") or {}
    by_tranche = ((record.get("exits") or {}).get("by_tranche") or {})
    snapshot_points = _snapshot_points_from_record(record)
    timeline = _timeline_events_from_record(record)

    tranche_configs = {
        str(item.get("name")): dict(item)
        for item in (engine.get("tranches") or [])
        if item.get("name")
    }

    ordered_names = [
        str(item.get("name"))
        for item in (engine.get("tranches") or [])
        if item.get("name")
    ]

    tranches = []
    for name in (ordered_names or ["A", "B"]):
        cfg = tranche_configs.get(name, {})
        book = by_tranche.get(name, {})
        signals = book.get("signals") or []
        fills = book.get("fills") or []
        success_fills = [fill for fill in fills if fill.get("success")]
        trigger = signals[0] if signals else None
        trigger_snapshot = (trigger or {}).get("snapshot") or {}
        trigger_pnl = _safe_float(trigger_snapshot.get("pnl_pct"), None)
        trigger_ts = (trigger or {}).get("timestamp")
        executed_at = None
        if success_fills:
            success_fills_sorted = sorted(
                success_fills,
                key=lambda item: (iso_to_epoch(item.get("timestamp")) or 0.0),
            )
            executed_at = success_fills_sorted[0].get("timestamp")
        if not executed_at:
            executed_at = book.get("completed_at")

        tranches.append({
            "name": name,
            "contracts": int(cfg.get("contracts", 0) or 0),
            "pct_of_position": _safe_float(cfg.get("pct_of_position"), 0.0) or 0.0,
            "trigger_count": len(signals),
            "triggered_at": trigger_ts,
            "trigger_reason": (trigger or {}).get("reason"),
            "trigger_snapshot": trigger_snapshot if trigger else None,
            "executed_at": executed_at,
            "executed_reason": book.get("reason"),
            "avg_exit_price": _weighted_fill_price(success_fills),
            "filled_qty": sum(int(fill.get("qty", 0) or 0) for fill in success_fills),
            "remaining_contracts": book.get("remaining_contracts"),
            "post_trigger_move": _post_move_window(snapshot_points, after_ts=trigger_ts, base_pnl=trigger_pnl),
            "post_execution_move": _post_move_window(
                snapshot_points,
                after_ts=executed_at,
                base_pnl=trigger_pnl,
            ),
            "signals": signals,
            "fills": fills,
        })

    return {
        "session": session,
        "entry": record.get("entry"),
        "engine": engine,
        "tranches": tranches,
        "timeline": timeline,
        "raw": record,
    }


