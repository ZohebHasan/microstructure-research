"""System-issue derivation — what banners + badges to show in the UI.

`compute_active_issues()` snapshots every "this is wrong right now"
condition the operator should know about: gateway down, read-only,
competing IBKR session, stale prev_close source, mid-swap, halt
engaged, etc. Each issue has a stable `id` so the UI can match the
same condition across polls; `detected_at` + `open_seconds` are
stamped so we can show "open for 2m 13s" badges.

Issues drop out of the return list as soon as the underlying
condition clears — there's no manual dismiss.
"""
from __future__ import annotations

import datetime as _dt
import threading
import time
from typing import Optional
from zoneinfo import ZoneInfo as _ZI


# Per-issue first-seen tracking for "open for X" badges. Reset on
# process restart (which is the right semantic — a new boot is a
# clean slate of issue history).
_issue_first_seen: dict[str, float] = {}
_issue_first_seen_lock = threading.Lock()


def get_competing_session_for_status() -> Optional[dict]:
    """Returns the competing-session signal IF still relevant. Auto-
    clears stale signals (>5 min old) once the gateway is healthy."""
    """Status-endpoint accessor — returns the competing-session signal IF
    it's still relevant. Auto-clears stale signals (>5 min old) once the
    gateway is healthy again so the banner doesn't get stuck."""
    try:
        from project003.broker.services import (
            get_competing_session_state, clear_competing_session_state,
        )
        from project003.data.l2_stream import get_l2_stream
    except Exception:
        return None
    sig = get_competing_session_state()
    if sig is None:
        return None
    # Auto-clear: signal is stale (>5 min) AND gateway is currently
    # connected AND not in read-only mode → conflict resolved.
    try:
        age = time.time() - float(sig.get("ts", 0.0))
        l2 = get_l2_stream()
        if (age > 300.0
                and getattr(l2, "_connected", False)
                and not getattr(l2, "_read_only_mode", False)):
            clear_competing_session_state()
            return None
    except Exception:
        pass
    return sig


def get_prev_close_source() -> str:
    """Read the module-level flag that get_previous_close keeps in sync.
    Returns one of "ibkr" / "yahoo" / "none"."""
    try:
        from project003.data import options as _opt
        return str(getattr(_opt, "prev_close_source", "none"))
    except Exception:
        return "none"


def compute_active_issues() -> list[dict]:
    """Derive currently-open issues from system state.

    Each issue has a stable `id` so the same underlying condition produces
    the same row across polls. `detected_at` is the first time we saw it
    in this process (resets across restarts). When the condition clears,
    the row disappears from the next call's return list.
    """
    from project003.data import market_stream
    from project003.data.l2_stream import get_l2_stream
    from project003.data import options as _opt
    import datetime as _dt
    from zoneinfo import ZoneInfo as _ZI
    import project003.config as _cfg_issues

    now_et = _dt.datetime.now(_ZI("America/New_York"))
    in_rth = (
        now_et.weekday() < 5
        and (now_et.hour, now_et.minute) >= (9, 30)
        and (now_et.hour, now_et.minute) < (16, 0)
    )
    live = bool(getattr(_cfg_issues, "IBKR_LIVE", False))

    raw: list[dict] = []

    ibkr = get_l2_stream()
    connected = bool(getattr(ibkr, "_connected", False))
    read_only = bool(getattr(ibkr, "_read_only_mode", False))
    competing = get_competing_session_for_status()

    if live and not connected:
        raw.append({
            "id": "ibkr_not_connected",
            "severity": "CRIT",
            "category": "broker",
            "title": "IBKR Gateway not connected",
            "body": "The live IBKR Gateway socket is down. Orders cannot be placed "
                    "and L2 / option quotes are not flowing. Most common cause: "
                    "weekly token rotation (Sunday 1:00 AM ET) needs a 2FA tap.",
            "action": {"label": "Reconnect", "endpoint": "/api/system/reconnect_gateway"},
        })

    if read_only:
        raw.append({
            "id": "ibkr_read_only",
            "severity": "CRIT",
            "category": "broker",
            "title": "IBKR API is in read-only mode",
            "body": "Live orders will be rejected. Usually means another IBKR "
                    "session (TWS desktop, mobile app, another API client) holds "
                    "the primary login. Log out elsewhere and reconnect.",
            "action": {"label": "Reconnect", "endpoint": "/api/system/reconnect_gateway"},
        })

    if competing:
        raw.append({
            "id": "competing_session",
            "severity": "CRIT",
            "category": "broker",
            "title": "Another IBKR session is logged in",
            "body": f"Detected IBKR error {competing.get('code')}: "
                    f"{competing.get('message') or ''}",
            "action": {"label": "Reconnect", "endpoint": "/api/system/reconnect_gateway"},
        })

    src = getattr(_opt, "prev_close_source", "none")
    if src == "yahoo":
        raw.append({
            "id": "prev_close_yahoo_fallback",
            "severity": "WARN",
            "category": "data",
            "title": "prev_close served from Yahoo fallback",
            "body": "IBKR's historical-bars endpoint isn't delivering, so gap_pct "
                    "is computed from Yahoo's most recent daily close. The fallback "
                    "can be stale or wrong in ways the system can't verify.",
            "action": None,
        })
    elif src == "none":
        raw.append({
            "id": "prev_close_unavailable",
            "severity": "CRIT",
            "category": "data",
            "title": "prev_close unavailable from any source",
            "body": "Both IBKR and Yahoo failed. gap_pct displays as 0%; any "
                    "entry gate that depends on gap_pct may misbehave.",
            "action": None,
        })

    # L2 freshness (only during RTH — after-hours staleness is expected)
    try:
        l2_health = market_stream.get_l2_health()
        age = l2_health.get("l2_last_update_ago_s")
        if in_rth and connected and (age is None or age > 30):
            raw.append({
                "id": "l2_stale",
                "severity": "WARN",
                "category": "data",
                "title": "L2 order book data stale",
                "body": f"Last L2 update: "
                        f"{age:.1f}s ago" if isinstance(age, (int, float)) else
                        "never received this session. "
                        "Model001 needs live book updates to score entries.",
                "action": None,
            })
    except Exception:
        pass

    # Position registry divergence — exact same check the reconcile worker
    # raises CRIT alerts for, but persisted here too so the issues page
    # shows a single row instead of repeating alert spam.
    try:
        from project003 import reliability as _rel
        recent = _rel.get_recent_alerts(limit=40)
        # If the latest divergence alert is "open" (newer than its reconverged
        # counterpart), flag it as an active issue.
        last_open = None
        last_resolved = None
        # Divergence detection is owned by services/periodic_reconcile.py
        # (single alert source as of 2026-05-15). The legacy per-fill
        # `"divergence"` source was retired along with reliability's
        # DivergenceMonitor class.
        _DIVERGENCE_SOURCES = ("periodic_reconcile_divergence",)
        for a in recent:
            if a.get("source") in _DIVERGENCE_SOURCES:
                msg = (a.get("message") or "").lower()
                if "reconverged" in msg:
                    last_resolved = a.get("ts")
                else:
                    last_open = a.get("ts")
        if last_open and (last_resolved is None or last_resolved < last_open):
            raw.append({
                "id": "position_divergence",
                "severity": "CRIT",
                "category": "position",
                "title": "Position registry diverged from IBKR",
                "body": "The position registry's qty doesn't match what IBKR "
                        "reports. Trade bookkeeping and stop sizing are based "
                        "on the registry, so a stale row can mean a wrong-sized "
                        "stop or a missed exit.",
                "action": None,
            })
    except Exception:
        pass

    # Mode swap in progress — visible so the operator doesn't try to trade
    # during a paper↔cash transition.
    try:
        from project003.services.mode_swap import get_swap_state
        if get_swap_state().get("status") == "swapping":
            raw.append({
                "id": "mode_swap_in_progress",
                "severity": "INFO",
                "category": "system",
                "title": "Paper ↔ Cash mode swap in progress",
                "body": "Streams are tearing down and re-bootstrapping against "
                        "the target gateway. Don't trade until the swap finishes.",
                "action": None,
            })
    except Exception:
        pass

    # Date-triggered reminder: PDT rule expected to be removed June 4, 2026.
    # On or after that date, switch IBKR account from cash → margin to
    # eliminate the T+1 settled-cash gate that throttles m002 to 3-5
    # trades/day. Margin account + no-PDT = unlimited day-trades on
    # unsettled funds.
    try:
        import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI
        today_et = _dt.datetime.now(_ZI("America/New_York")).date()
        if today_et >= _dt.date(2026, 6, 4):
            raw.append({
                "id": "shift_to_margin_post_pdt",
                "severity": "INFO",
                "category": "system",
                "title": "PDT rule removed — time to upgrade to margin account",
                "body": "As of 2026-06-04 the $25K PDT rule should be lifted. "
                        "Switch the IBKR account from cash to margin to "
                        "eliminate the T+1 settled-cash gate. This unblocks "
                        "m002 from the 3-5 trades/day constraint to ~15/day.",
                "action": None,
            })
    except Exception:
        pass

    # Stamp first_seen + duration. Drop tracking rows for ids that didn't
    # re-emit this call.
    now_ts = time.time()
    active_ids = {iss["id"] for iss in raw}
    with _issue_first_seen_lock:
        for stale_id in list(_issue_first_seen.keys()):
            if stale_id not in active_ids:
                _issue_first_seen.pop(stale_id, None)
        for iss in raw:
            iid = iss["id"]
            if iid not in _issue_first_seen:
                _issue_first_seen[iid] = now_ts
            first = _issue_first_seen[iid]
            iss["detected_at"] = _dt.datetime.fromtimestamp(
                first, tz=_ZI("America/New_York")
            ).isoformat(timespec="seconds")
            iss["open_seconds"] = round(now_ts - first, 1)

    return raw
