"""Jinja UI page routes — every HTMLResponse-returning endpoint
that the browser hits directly (not the JSON API).

All page routes set `Cache-Control: no-store` so template edits land
without users having to clear site data. Static assets (CSS/JS) are
versioned via `?v=` query parameter and stay cacheable.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

router = APIRouter(tags=["pages"])

# Lazy references to the FastAPI app's `templates` instance + auth helper,
# pulled from app.py at import-time. Doing this inside handler bodies
# would force a circular-import dance; doing it once at module load
# keeps the handlers clean.
def _get_templates():
    from project003.app import templates
    return templates


def _get_auth():
    from project003 import auth as _a
    return _a


@router.get("/", response_class=HTMLResponse)
async def root(request: Request):
    """Manual desk is the home page (2026-05-31 manual-only deployment)."""
    from fastapi.responses import RedirectResponse
    if not _get_auth().is_authenticated(request):
        return _get_templates().TemplateResponse(request, "landing.html", {})
    resp = _get_templates().TemplateResponse(request, "manual.html",
                                             {"page": "manual"})
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp


@router.get("/manual", response_class=HTMLResponse)
async def manual_page(request: Request):
    resp = _get_templates().TemplateResponse(request, "manual.html",
                                             {"page": "manual"})
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp


@router.get("/log", response_class=HTMLResponse)
async def log_page(request: Request):
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/accounting", status_code=303)


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_redirect(request: Request):
    """Legacy /dashboard → manual (m001/m002 dashboard archived)."""
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/manual", status_code=303)


# Model pages (m001, m002) are NOT mounted in the manual-only deployment.
# Restore here if a model is re-enabled.


@router.get("/status", response_class=HTMLResponse)
async def status_page(request: Request):
    resp = _get_templates().TemplateResponse(request, "status.html", {"page": "status"})
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp


@router.get("/accounting", response_class=HTMLResponse)
async def accounting_page(request: Request):
    """Accounting / P&L analytics page — calendar, daily history,
    period totals, performance metrics. Replaces /log."""
    resp = _get_templates().TemplateResponse(request, "accounting.html",
                                       {"page": "accounting"})
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp


@router.get("/system", response_class=HTMLResponse)
async def system_page(request: Request):
    """System dashboard on steroids — process, streams, allocator,
    OMS, models, issues, positions in one comprehensive view."""
    resp = _get_templates().TemplateResponse(request, "system.html",
                                       {"page": "system"})
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp


@router.get("/issues", response_class=HTMLResponse)
async def issues_page(request: Request):
    resp = _get_templates().TemplateResponse(request, "issues.html", {"page": "issues"})
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return resp
