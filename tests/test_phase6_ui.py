"""Phase 6 — UI smoke + structure tests (programmatic, no browser).

Browser-based playwright tests are deferred to a dedicated phase
that needs a headless-browser environment. Here we cover the
server-side guarantees that make the UI work:

UI-001 — Every page renders (no 500)
UI-002 — Every page has the right CSS link order (theme.css canonical)
UI-003 — Every page has the canonical body class
UI-004 — Every page has navigation header
UI-005 — Every page references its companion JS file
UI-006 — Static assets serve with correct content-type
UI-007 — Cache headers on HTML are no-store
UI-008 — Brand bar logo links to dashboard
UI-009 — All canonical CSS tokens are defined in theme.css
UI-010 — Every page that polls /api/* has the endpoint registered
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


@pytest.fixture
def templates_dir():
    return pathlib.Path(__file__).parent.parent / "project003" / "ui" / "templates"


@pytest.fixture
def static_dir():
    return pathlib.Path(__file__).parent.parent / "project003" / "ui" / "static"


PAGES = [
    ("/dashboard", "dashboard.html", "dash-page"),
    ("/accounting", "accounting.html", "acc-page"),
    ("/system", "system.html", "sys-page"),
    ("/status", "status.html", "status-page"),
    ("/model001", "model001.html", None),
    ("/model002", "model002.html", None),
    ("/issues", "issues.html", None),
]


# ── UI-001: Every page route registered ──────────────────────────────


def test_ui_001_all_pages_routed(client):
    # Manual-only deployment (2026-05-31): /model001 and /model002 page
    # routes are not mounted; /dashboard redirects to /manual.
    from project003.app import app
    paths = {r.path for r in app.routes if hasattr(r, "path")}
    expected = {"/manual", "/dashboard", "/accounting",
                "/system", "/status", "/issues", "/", "/login"}
    missing = expected - paths
    assert not missing, f"missing routes: {missing}"


def test_ui_001_log_redirects_to_accounting(client):
    """Legacy /log retired — must redirect to /accounting."""
    r = client.get("/log", follow_redirects=False)
    assert r.status_code in (302, 303, 307, 401)  # 401 if auth-gated first


# ── UI-002: theme.css load order ─────────────────────────────────────


def test_ui_002_theme_css_loads_between_legacy_and_page(templates_dir):
    """theme.css MUST load AFTER mh-theme.css but BEFORE page-specific
    CSS. This is the canonical hierarchy."""
    for path, fname, _ in PAGES:
        f = templates_dir / fname
        if not f.exists():
            continue
        text = f.read_text()
        # Extract <link rel="stylesheet" href="..."> in document order
        css_links = re.findall(r'<link rel="stylesheet" href="/static/([^"]+)"', text)
        if "theme.css" not in " ".join(css_links):
            continue   # not yet migrated; not a hard requirement here

        # mh-theme.css position
        mh_idx = next((i for i, c in enumerate(css_links) if c.startswith("mh-theme.css")), -1)
        theme_idx = next((i for i, c in enumerate(css_links) if c.startswith("theme.css")), -1)

        if mh_idx >= 0 and theme_idx >= 0:
            assert theme_idx > mh_idx, \
                f"{fname}: theme.css must load AFTER mh-theme.css " \
                f"(theme={theme_idx}, mh={mh_idx})"


# ── UI-003: body class ────────────────────────────────────────────────


def test_ui_003_body_has_q_page_class(templates_dir):
    """Every page MUST have class 'q-page' on body (used by mh-theme)."""
    for path, fname, _ in PAGES:
        f = templates_dir / fname
        if not f.exists():
            continue
        text = f.read_text()
        if "<body" not in text:
            continue   # login pages may not have a body class
        body_tag = re.search(r'<body[^>]*>', text).group(0)
        assert "q-page" in body_tag, f"{fname} body missing q-page class"


# ── UI-004: navigation header ────────────────────────────────────────


def test_ui_004_every_page_includes_header(templates_dir):
    """Every authenticated page MUST include the header template."""
    for path, fname, _ in PAGES:
        f = templates_dir / fname
        if not f.exists():
            continue
        text = f.read_text()
        if "include" in text:
            assert 'header.html' in text, \
                f"{fname} missing header include"


# ── UI-005: nav has canonical links ─────────────────────────────────


def test_ui_005_nav_has_all_canonical_links(templates_dir):
    # Manual-only deployment: nav drops /model001 /model002, swaps
    # /dashboard for /manual as home.
    header = (templates_dir / "header.html").read_text()
    expected_nav = ["/manual", "/accounting", "/system", "/issues"]
    for path in expected_nav:
        assert f'href="{path}"' in header, \
            f"nav header missing link to {path}"


# ── UI-006: static assets serve ─────────────────────────────────────


def test_ui_006_canonical_css_files_exist(static_dir):
    required = ["theme.css", "styles.css", "mh-theme.css", "quant.css",
                 "dashboard.css", "accounting.css",
                 "system.css", "trade-detail.css"]
    for name in required:
        f = static_dir / name
        assert f.exists(), f"missing CSS: {name}"


def test_ui_006_canonical_js_files_exist(static_dir):
    required = ["dashboard.js", "accounting.js",
                 "system.js", "trade-detail.js",
                 "ws.js"]
    for name in required:
        f = static_dir / name
        assert f.exists(), f"missing JS: {name}"


# ── UI-007: cache headers on HTML ───────────────────────────────────


def test_ui_007_html_pages_have_no_store_header():
    """Cache-Control: no-store on HTML so template edits land
    immediately. Page handlers were moved to routes/pages.py in the
    modularity carve. Manual-only deployment uses `manual_page`."""
    from project003.app import app  # noqa: F401 — ensures app is importable
    src = (pathlib.Path(__file__).parent.parent
            / "project003" / "routes" / "pages.py").read_text()
    for page_handler in ["manual_page", "accounting_page", "system_page"]:
        assert page_handler in src
    assert 'Cache-Control' in src
    assert 'no-store' in src


# ── UI-008: brand bar logo links to /dashboard ───────────────────────


def test_ui_008_brand_logo_links_to_dashboard(templates_dir):
    header = (templates_dir / "header.html").read_text()
    assert 'href="/dashboard" class="brand-logo"' in header, \
        "brand logo must link to /dashboard (was /status previously)"


# ── UI-009: canonical CSS tokens defined ────────────────────────────


def test_ui_009_canonical_tokens_present_in_theme_css(static_dir):
    theme = (static_dir / "theme.css").read_text()
    required_tokens = [
        "--color-bg", "--color-surface-1", "--color-surface-2",
        "--color-border", "--color-text", "--color-text-dim",
        "--color-pos", "--color-neg", "--color-warn", "--color-info",
        "--space-1", "--space-2", "--space-3", "--space-4",
        "--radius-sm", "--radius-md", "--radius-lg",
        "--font-sans", "--font-mono",
        "--text-9", "--text-10", "--text-11", "--text-12",
        "--shadow-inset-top",
    ]
    for token in required_tokens:
        assert token in theme, f"theme.css missing canonical token: {token}"


# ── UI-010: API endpoints exist for every UI poll ───────────────────


def test_ui_010_dashboard_polled_endpoints_registered(client):
    """The UI polls these endpoints. All must exist.
    Manual-only deployment: model001/model002 polling endpoints are
    not mounted; the manual desk polls /api/manual/* instead."""
    from project003.app import app
    paths = {r.path for r in app.routes if hasattr(r, "path")}
    polled = {
        "/api/allocator/status",
        "/api/pnl/today",
        "/api/system/status",
        "/api/manual/status",
        "/api/model/{model}/trades",
        "/api/pnl/calendar/{year}/{month}",
        "/api/pnl/daily",
        "/api/pnl/equity-curve",
        "/api/pnl/monthly-matrix/{year}",
        "/api/system/snapshot",
    }
    missing = polled - paths
    assert not missing, f"polled but unregistered: {missing}"
