"""Login / 2FA / logout — single-user session authentication routes.

The middleware that gates every OTHER route on a valid session cookie
lives in `project003.auth` and is added in app.py. THIS file just
contains the form-handlers that issue + clear the cookie.

`templates` is imported lazily (function-local) so this module can be
loaded before app.py has finished constructing the `Jinja2Templates`
instance.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from project003 import auth as _auth

router = APIRouter(tags=["auth"])


def _templates():
    """Lazy resolve — app.py defines `templates` after this module loads."""
    from project003.app import templates
    return templates


def _client_ip(request: Request) -> str:
    """Trust X-Forwarded-For from nginx (single hop, set by our config)."""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if _auth.is_authenticated(request):
        return RedirectResponse(url="/dashboard", status_code=303)
    return _templates().TemplateResponse(request, "login.html", {})


@router.post("/login")
async def login_submit(request: Request):
    ip = _client_ip(request)
    if _auth.is_rate_limited("login", ip):
        return _templates().TemplateResponse(
            request, "login.html",
            {"error": "too many attempts — wait a few minutes"},
            status_code=429,
        )
    form = await request.form()
    password = (form.get("password") or "").strip()
    if not _auth.check_password(password):
        _auth.record_failure("login", ip)
        return _templates().TemplateResponse(
            request, "login.html",
            {"error": "wrong password"}, status_code=401,
        )
    if not _auth.totp_enrolled():
        # Refuse: re-enrollment must happen via SSH (scripts/reset_2fa.py).
        return _templates().TemplateResponse(
            request, "login.html",
            {"error": "2FA not enrolled — contact administrator"},
            status_code=503,
        )
    _auth.clear_failures("login", ip)
    resp = RedirectResponse(url="/login/2fa", status_code=303)
    _auth.issue_password_step_cookie(resp)
    return resp


@router.get("/login/2fa", response_class=HTMLResponse)
async def login_2fa_page(request: Request):
    if _auth.is_authenticated(request):
        return RedirectResponse(url="/dashboard", status_code=303)
    if not _auth.is_password_verified(request):
        return RedirectResponse(url="/login", status_code=303)
    return _templates().TemplateResponse(request, "login_2fa.html", {})


@router.post("/login/2fa")
async def login_2fa_submit(request: Request):
    if not _auth.is_password_verified(request):
        return RedirectResponse(url="/login", status_code=303)
    ip = _client_ip(request)
    if _auth.is_rate_limited("totp", ip):
        return _templates().TemplateResponse(
            request, "login_2fa.html",
            {"error": "too many attempts — wait a few minutes"},
            status_code=429,
        )
    form = await request.form()
    code = (form.get("code") or "").strip()
    if not _auth.verify_totp(code):
        _auth.record_failure("totp", ip)
        return _templates().TemplateResponse(
            request, "login_2fa.html",
            {"error": "invalid code"}, status_code=401,
        )
    _auth.clear_failures("totp", ip)
    _auth.clear_failures("login", ip)
    resp = RedirectResponse(url="/dashboard", status_code=303)
    _auth.issue_session_cookie(resp)
    _auth.clear_password_step_cookie(resp)
    return resp


@router.post("/logout")
async def logout(request: Request):
    resp = RedirectResponse(url="/", status_code=303)
    _auth.clear_session_cookie(resp)
    _auth.clear_password_step_cookie(resp)
    return resp
