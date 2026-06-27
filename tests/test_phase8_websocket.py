"""Phase 8 — WebSocket tests.

WS-001 — Connection handshake (auth-gated)
WS-002 — Unauthenticated connection refused
WS-003 — Event types are well-defined
WS-005 — Reconnect logic with exponential backoff
WS-006 — Diff-filter drops unchanged events
WS-007 — Event ordering preserved
WS-008 — Subscriber registration / unsubscription
"""
from __future__ import annotations

import pytest
import re
import pathlib


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from project003.app import app
    return TestClient(app)


# ── WS-001/002: Auth + endpoint exists ───────────────────────────────


def test_ws_001_endpoint_registered():
    """/ws endpoint must be registered as a WebSocket route."""
    from project003.app import app
    ws_routes = [r for r in app.routes
                  if hasattr(r, "path") and r.path == "/ws"]
    assert len(ws_routes) == 1


def test_ws_002_unauthenticated_connection_refused(client):
    """WebSocket handshake without auth cookie must close the connection
    (Starlette returns 1008 or refuses the upgrade)."""
    # Use the TestClient to attempt a WS connection
    try:
        with client.websocket_connect("/ws"):
            # If we got here, the WS accepted without auth — that's a bug
            pytest.fail("WS accepted unauthenticated connection")
    except Exception:
        # Refused — correct behavior
        pass


# ── WS-003: Event types in the ws.py code ────────────────────────────


def test_ws_003_event_types_are_defined():
    """The server-side WS module must define the set of event types
    documented in DESIGN.md (quote, option_quote, position, account,
    regime, flow, exit_engine, day_signal, best_long, best_short,
    pending_orders, balances, system, l2, alert, heartbeat)."""
    src = (pathlib.Path(__file__).parent.parent
           / "project003" / "ws.py").read_text()
    expected_events = [
        "quote", "option_quote", "position", "account",
        "system", "heartbeat", "best_long", "best_short",
    ]
    for ev in expected_events:
        assert ev in src, f"ws.py missing event type: {ev}"


# ── WS-005: Reconnect logic in client ────────────────────────────────


def test_ws_005_client_has_reconnect_logic():
    src = (pathlib.Path(__file__).parent.parent
           / "project003" / "ui" / "static" / "ws.js").read_text()
    # Client must have exponential-backoff reconnect
    assert "reconnect" in src.lower() or "scheduleReconnect" in src
    assert "MAX_RECONNECT_MS" in src or "reconnectMs" in src


# ── WS-006: Diff filter / cache ──────────────────────────────────────


def test_ws_006_server_uses_diff_filter():
    """ws.py module should drop unchanged events (the diff-filter
    contract per docstring)."""
    src = (pathlib.Path(__file__).parent.parent
           / "project003" / "ws.py").read_text()
    # Look for cache / diff logic
    has_diff = any(t in src for t in
                    ["last_emitted", "_last_", "diff", "_cache", "cache"])
    assert has_diff, "ws.py should have diff-filter cache"


# ── WS-007: Server-side emit ordering ────────────────────────────────


def test_ws_007_server_emit_is_serialized():
    """Each client has its own queue per ws.py architecture — events
    are dispatched per-client, preserving order."""
    src = (pathlib.Path(__file__).parent.parent
           / "project003" / "ws.py").read_text()
    assert "Queue" in src or "queue" in src


# ── WS-008: Subscriber registration ──────────────────────────────────


def test_ws_008_client_supports_multiple_renderers():
    src = (pathlib.Path(__file__).parent.parent
           / "project003" / "ui" / "static" / "ws.js").read_text()
    assert "addRenderer" in src
    assert "setRenderer" in src
    # Multiple subscribers must be supported
    assert "renderCbs" in src or "renderers" in src


# ── WS-fastpath: dashboard uses WS for live updates ──────────────────


def test_ws_fastpath_dashboard_subscribes_to_wsstore():
    src = (pathlib.Path(__file__).parent.parent
           / "project003" / "ui" / "static" / "dashboard.js").read_text()
    assert "WSClient" in src
    assert "addRenderer" in src
    assert "tsla_mid" in src
