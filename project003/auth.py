"""Single-user session auth: password + TOTP 2FA.

Login flow:
    1. POST /login with password → if right, issue short-lived "password verified"
       cookie and redirect to /login/2fa (or /setup-2fa if TOTP not enrolled).
    2. POST /login/2fa with 6-digit code → if right, issue full session cookie
       and redirect to /dashboard.

Secrets:
    LOGIN_PASSWORD       — plaintext password, set in /home/ubuntu/.trading-env
    SESSION_SECRET       — used to sign cookies; ephemeral random if unset
    COOKIE_SECURE=1      — only send cookies over HTTPS (default)

TOTP secret is stored in project003/runtime/totp.json (mode 0600, app-owned).
To reset 2FA (e.g. lost phone): ssh in, `rm project003/runtime/totp.json`,
log in with password, the next login will trigger re-enrollment.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets as _secrets_mod
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pyotp
from fastapi import Request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, RedirectResponse

SESSION_COOKIE = "mh_session"
PASSWORD_COOKIE = "mh_pw"
SESSION_MAX_AGE_S = 60 * 60 * 24 * 30   # 30 days
PASSWORD_STEP_TTL = 5 * 60              # 5 minutes to complete 2FA after password

TOTP_FILE = Path("project003/runtime/totp.json")
TOTP_ISSUER = "Mostafa Hasan"
TOTP_ACCOUNT = "owner"

_PUBLIC_PATHS = {"/", "/login", "/login/2fa", "/logout", "/healthz", "/readyz",
                 "/openapi.json", "/docs", "/redoc"}


def _secret() -> str:
    s = os.getenv("SESSION_SECRET")
    if s:
        return s
    cached = getattr(_secret, "_value", None)
    if cached is None:
        print("[AUTH] SESSION_SECRET unset — using ephemeral secret (sessions reset on restart)")
        cached = _secrets_mod.token_urlsafe(48)
        _secret._value = cached
    return cached


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(_secret(), salt="mh-login")


def _expected_password() -> Optional[str]:
    return os.getenv("LOGIN_PASSWORD") or None


def check_password(provided: str) -> bool:
    expected = _expected_password()
    if not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


# ── TOTP ───────────────────────────────────────────────────

def _load_totp_secret() -> Optional[str]:
    env = os.getenv("TOTP_SECRET")
    if env:
        return env
    if TOTP_FILE.exists():
        try:
            return json.loads(TOTP_FILE.read_text()).get("secret")
        except Exception:
            return None
    return None


def totp_enrolled() -> bool:
    return bool(_load_totp_secret())


def verify_totp(code: str) -> bool:
    secret = _load_totp_secret()
    if not secret:
        return False
    code = (code or "").strip().replace(" ", "")
    if not code.isdigit() or len(code) not in (6, 8):
        return False
    return pyotp.TOTP(secret).verify(code, valid_window=1)  # ±30s tolerance


def generate_totp_secret() -> str:
    """Random base32 secret. Caller is responsible for confirming + persisting."""
    return pyotp.random_base32()


def totp_provisioning_uri(secret: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=TOTP_ACCOUNT, issuer_name=TOTP_ISSUER)


def save_totp_secret(secret: str) -> None:
    TOTP_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOTP_FILE.write_text(json.dumps({
        "secret": secret,
        "enrolled_at": datetime.now(timezone.utc).isoformat(),
    }))
    try:
        os.chmod(TOTP_FILE, 0o600)
    except Exception:
        pass


# ── Cookies ────────────────────────────────────────────────

def _cookie_kwargs() -> dict:
    # F38 fix (2026-05-14 audit): SameSite=Strict blocks every cross-
    # site fetch from carrying the cookie, eliminating the CSRF
    # surface for JSON POSTs initiated by a hostile page. We're a
    # single-operator system — there are no third-party deep links
    # we need to preserve, so Strict is appropriate. Set via env so
    # operators can opt back to Lax if they ever surface a deep-link
    # workflow.
    return {
        "httponly": True,
        "secure": os.getenv("COOKIE_SECURE", "1") == "1",
        "samesite": os.getenv("COOKIE_SAMESITE", "strict"),
        "path": "/",
    }


def issue_session_cookie(response, user: str = "owner") -> None:
    token = _serializer().dumps({"u": user, "iat": datetime.now(timezone.utc).isoformat()})
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_MAX_AGE_S, **_cookie_kwargs())


def clear_session_cookie(response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/")


def issue_password_step_cookie(response) -> None:
    token = _serializer().dumps({"step": "password",
                                 "iat": datetime.now(timezone.utc).isoformat()})
    response.set_cookie(PASSWORD_COOKIE, token, max_age=PASSWORD_STEP_TTL, **_cookie_kwargs())


def clear_password_step_cookie(response) -> None:
    response.delete_cookie(PASSWORD_COOKIE, path="/")


def is_authenticated(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return False
    try:
        _serializer().loads(token, max_age=SESSION_MAX_AGE_S)
        return True
    except (BadSignature, SignatureExpired):
        return False


def is_password_verified(request: Request) -> bool:
    token = request.cookies.get(PASSWORD_COOKIE)
    if not token:
        return False
    try:
        data = _serializer().loads(token, max_age=PASSWORD_STEP_TTL)
        return data.get("step") == "password"
    except (BadSignature, SignatureExpired):
        return False


# ── Rate limiter ───────────────────────────────────────────
# In-memory per-(scope, ip) sliding-window counter. After RL_MAX_FAILS bad
# attempts inside RL_WINDOW_S seconds, the key is locked for RL_LOCKOUT_S.
# Single-process deployment, no shared state required.
RL_MAX_FAILS = 5
RL_WINDOW_S = 15 * 60   # count failures over the last 15 min
RL_LOCKOUT_S = 15 * 60  # 15-min lockout after threshold

_rl_lock = threading.Lock()
_rl_state: dict[tuple[str, str], dict] = {}


def _rl_key(scope: str, ip: str) -> tuple[str, str]:
    return (scope, ip or "unknown")


def is_rate_limited(scope: str, ip: str) -> bool:
    now = time.time()
    with _rl_lock:
        st = _rl_state.get(_rl_key(scope, ip))
        if not st:
            return False
        if st.get("locked_until", 0) > now:
            return True
        # Expire old failure timestamps
        st["fails"] = [t for t in st.get("fails", []) if now - t < RL_WINDOW_S]
        if len(st["fails"]) >= RL_MAX_FAILS:
            st["locked_until"] = now + RL_LOCKOUT_S
            st["fails"] = []
            return True
        return False


def record_failure(scope: str, ip: str) -> None:
    now = time.time()
    with _rl_lock:
        st = _rl_state.setdefault(_rl_key(scope, ip), {"fails": [], "locked_until": 0})
        st["fails"].append(now)
        st["fails"] = [t for t in st["fails"] if now - t < RL_WINDOW_S]
        if len(st["fails"]) >= RL_MAX_FAILS:
            st["locked_until"] = now + RL_LOCKOUT_S
            st["fails"] = []


def clear_failures(scope: str, ip: str) -> None:
    with _rl_lock:
        _rl_state.pop(_rl_key(scope, ip), None)


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path.startswith("/static/") or path in _PUBLIC_PATHS:
            return await call_next(request)
        # CRITICAL: Admin live-test endpoints REQUIRE both (a) a valid
        # session cookie AND (b) MH_ALLOW_LIVE_TEST=1. The env flag is an
        # *additional* gate on top of session auth; it is NEVER a bypass.
        #
        # The previous "loopback-only bypass" was broken (F-AUT-001):
        # uvicorn sits behind nginx, which always proxies from 127.0.0.1.
        # `request.client.host` is the nginx upstream, not the actual
        # client, so the loopback check was a no-op — any internet client
        # could hit the admin endpoints once the env flag was set.
        if path.startswith("/api/admin/live-test"):
            if os.getenv("MH_ALLOW_LIVE_TEST") != "1":
                return JSONResponse(
                    {"detail": "live-test endpoints disabled "
                               "(MH_ALLOW_LIVE_TEST not set)"},
                    status_code=403,
                )
            # Fall through to the session check below — both gates required.
        if is_authenticated(request):
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse({"detail": "not authenticated"}, status_code=401)
        return RedirectResponse(url="/login", status_code=303)
