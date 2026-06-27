"""Orphan-position scanner.

An "orphan" is a broker position whose (broker, osi_symbol) has no
corresponding row in our position registry — either because the
registry write lost (crash mid-fill) or because the broker filled
something we don't think we ordered. Either way, real money sitting
in a place the system doesn't know about.

`scan_for_orphans()` is called periodically (every 10s by the
reconcile loop) and on-demand by the `/api/positions/orphans/rescan`
endpoint. It:
  - Pulls IBKR's full position list
  - Pulls our registry's open rows
  - Diffs them
  - Applies a grace window so newly-filled-but-not-yet-registered
    orders don't false-positive
  - Stashes the result for the UI badge + raises CRIT alerts on
    set-change

It does NOT auto-claim. Adoption is operator-driven.
"""
from __future__ import annotations

import datetime
import time
import traceback
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


# Module-level state. Single instance — never instantiate twice.
_orphan_scan_state: dict = {
    "last_scan": 0.0,
    "orphans": [],
    "orphans_updated_at": None,
    "last_alert_key": None,
}

# Grace window: a broker position visible to IBKR but not yet in the
# registry. There's a tiny race between `ib.positions()` reflecting a
# fresh fill and `_register_entry_fills` writing the row.
_ORPHAN_GRACE_S = 3.0
_orphan_first_seen: dict[str, float] = {}


def get_scan_state() -> dict:
    """Read-only snapshot for endpoints + diagnostics."""
    return dict(_orphan_scan_state)


def scan_for_orphans(*, force: bool = False) -> list[dict]:
    """Compare IBKR positions against the registry. Throttled to once
    per 10s; `force=True` bypasses the throttle.

    Returns the orphan list. Side effects:
      - Updates `_orphan_scan_state["orphans"]` + timestamp
      - Logs each orphan (rate-limited to set-change or 60s)
      - Raises CRIT alert on set-change
      - Resets the manual-side trade lock ONLY when broker, registry,
        AND allocator all agree on flat
    """
    now = time.time()
    if not force and now - _orphan_scan_state["last_scan"] < 10.0:
        return _orphan_scan_state["orphans"]
    _orphan_scan_state["last_scan"] = now

    try:
        from project003.broker.services import get_all_broker_option_positions
        from project003.positions import get_unowned_broker_positions, get_open_positions
        from project003.broker.strategy import reset_trade_lock

        broker_positions = get_all_broker_option_positions()
        if not broker_positions:
            _orphan_scan_state["orphans"] = []
            _orphan_scan_state["orphans_updated_at"] = (
                datetime.datetime.now(ET).isoformat()
            )
            _orphan_first_seen.clear()
            # F-CON-003: only reset trade-lock when broker is truly
            # flat AND registry has no open rows AND no entry is
            # mid-flight (both manual desk + allocator-side claims).
            # Lazy imports here — app.py owns `_state_lock` + `_entry_state`
            # and circular import would crash module load.
            try:
                from project003.lifecycle.state import state_lock as _state_lock, entry_state as _entry_state
                with _state_lock:
                    entry_inflight = bool(_entry_state.get("inflight"))
            except Exception:
                entry_inflight = False
            if not get_open_positions() and not entry_inflight:
                try:
                    from project003.allocator import get_capital_allocator
                    has_claim = bool(get_capital_allocator()._claims)
                except Exception:
                    has_claim = False
                if not has_claim:
                    reset_trade_lock()
            return []

        unowned = get_unowned_broker_positions(broker_positions, broker="ibkr")
        # Filter zero-qty (IBKR sometimes returns flat rows in the
        # snapshot for symbols you used to hold).
        unowned = [bp for bp in unowned if int(bp.get("qty", 0) or 0) != 0]

        # Grace window: track first-seen time per OSI.
        live_osis = {bp["osi_symbol"] for bp in unowned}
        for osi in list(_orphan_first_seen.keys()):
            if osi not in live_osis:
                _orphan_first_seen.pop(osi, None)
        for osi in live_osis:
            _orphan_first_seen.setdefault(osi, now)

        orphans = [
            bp for bp in unowned
            if (now - _orphan_first_seen[bp["osi_symbol"]]) >= _ORPHAN_GRACE_S
        ]

        _orphan_scan_state["orphans"] = orphans
        _orphan_scan_state["orphans_updated_at"] = (
            datetime.datetime.now(ET).isoformat()
        )

        if orphans:
            current_key = tuple(sorted(bp.get("osi_symbol", "") for bp in orphans))
            last_log_key = _orphan_scan_state.get("last_print_key")
            last_log_ts = _orphan_scan_state.get("last_print_ts", 0.0)
            now_ts = time.time()
            # F-OBS-012: rate-limit per-orphan print to set-change or 60s.
            if current_key != last_log_key or (now_ts - last_log_ts) >= 60.0:
                for bp in orphans:
                    print(
                        f"[ORPHAN] {bp.get('osi_symbol')} qty={bp.get('qty')} "
                        f"avg=${bp.get('avg_price', 0):.4f} — "
                        f"not in position registry, awaiting operator adoption"
                    )
                _orphan_scan_state["last_print_key"] = current_key
                _orphan_scan_state["last_print_ts"] = now_ts
            # CRIT alert debounced to set-change.
            try:
                if current_key != _orphan_scan_state.get("last_alert_key"):
                    from project003 import reliability as _rel
                    _rel.alert(
                        "CRIT", "orphan_position",
                        f"{len(orphans)} broker position(s) not in "
                        f"registry — engaging system panic",
                        orphans=[{
                            "osi_symbol": bp.get("osi_symbol"),
                            "qty": bp.get("qty"),
                            "avg_price": bp.get("avg_price"),
                        } for bp in orphans],
                    )
                    _orphan_scan_state["last_alert_key"] = current_key
            except Exception:
                traceback.print_exc()
            # Full panic: an orphan is the system observing its own
            # failure (broker filled something we don't think we
            # ordered, or registry-write crashed mid-fill). Halt both
            # models, market-close every position, lock the system
            # until operator clears via /api/system/panic/clear.
            # trigger_panic is idempotent — repeat orphans during the
            # same panic just append to the incident log.
            try:
                from project003.services.panic import trigger_panic
                trigger_panic("orphan_position", {
                    "orphans": [{
                        "osi_symbol": bp.get("osi_symbol"),
                        "qty": bp.get("qty"),
                        "avg_price": bp.get("avg_price"),
                    } for bp in orphans],
                })
            except Exception:
                traceback.print_exc()
        # F-OBS-004: do NOT reset `last_alert_key` when orphans is
        # momentarily empty — flicker between IBKR fill + registry
        # write would re-fire CRIT every cycle otherwise.
        return orphans
    except Exception as e:
        print(f"[ORPHAN SCAN] exception: {e}")
        traceback.print_exc()
        return _orphan_scan_state.get("orphans", [])
